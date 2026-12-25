import json

from django.db import models, transaction
from django.shortcuts import get_object_or_404
from django.http import FileResponse, Http404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAdminUser
from rest_framework.response import Response

from web.models import RentalItem, RentalOrder, RentalOrderLine, RentalReturn
from .ledger import staff_region
from .notices import notify
from .permissions import IsCustomer
from .sharing import audit


class Line(serializers.Serializer):
    id = serializers.SlugField()
    quantity = serializers.IntegerField(min_value=1)


def order_data(order):
    return {
        "id": f"RNT-{order.pk}",
        "order_id": order.pk,
        "status": order.status,
        "reason": order.reason,
        "ordered_on": order.created_at,
        "completed_at": order.completed_at,
        "items": [
            {"id": r.item.code, "line_id": r.pk, "name": r.name_snapshot,
             "quantity": r.quantity, "requested_quantity": r.quantity,
             "confirmed_quantity": r.confirmed_quantity, "returned_quantity": r.returned_quantity,
             "returns": [{"id": ret.pk, "quantity": ret.quantity, "status": ret.status,
                          "requested_at": ret.created_at, "reviewed_at": ret.reviewed_at,
                          "reason": ret.reason} for ret in r.returns.all()]}
            for r in order.items.all()
        ],
    }


@api_view(["GET", "POST"])
@permission_classes([IsCustomer])
@transaction.atomic
def rentals(request):
    company = request.user.customer_company
    items = RentalItem.objects.filter(region_id=company.region_id, is_active=True)
    if request.method == "GET":
        orders = company.rental_orders.prefetch_related("items__item", "items__returns").order_by("-pk")
        return Response(
            {
                "items": [
                    {
                        "id": i.code,
                        "name": i.name,
                        "icon": i.icon,
                        "image_id": i.pk if i.image else None,
                        "description": i.description,
                        "category": i.category,
                        "available": i.available,
                    }
                    for i in items.order_by("name")
                ],
                "orders": [order_data(o) for o in orders],
            }
        )
    rows = Line(many=True, data=request.data.get("items"), allow_empty=False)
    rows.is_valid(raise_exception=True)
    quantities = {r["id"]: r["quantity"] for r in rows.validated_data}
    selected = list(items.filter(code__in=quantities).order_by("pk"))
    if (
        not company.region_id
        or len(quantities) != len(rows.validated_data)
        or len(selected) != len(quantities)
        or any(i.available < quantities[i.code] for i in selected)
    ):
        raise ValidationError("Choose available quantities from your region.")
    order = RentalOrder.objects.create(
        company=company, region_id=company.region_id, created_by=request.user
    )
    for i in selected:
        RentalOrderLine.objects.create(
            order=order,
            item=i,
            name_snapshot=i.name,
            quantity=quantities[i.code],
            created_by=request.user,
        )
    audit(request.user, "rental.requested", order)
    return Response(order_data(order), status=201)


def _deduct_stock(order, confirmed_quantities=None):
    """Lock every line and stock row; use original quantities for legacy confirmations."""
    lines = list(order.items.select_for_update().order_by("item_id"))
    if not lines:
        raise ValidationError("An empty rental order cannot be confirmed.")
    if confirmed_quantities is None:
        quantities = {line.item_id: line.quantity for line in lines}
    else:
        if not isinstance(confirmed_quantities, dict) or set(confirmed_quantities) != {str(line.pk) for line in lines}:
            raise ValidationError("Enter confirmed quantities for every requested item.")
        quantities = {}
        for line in lines:
            quantity = confirmed_quantities[str(line.pk)]
            if type(quantity) is not int or not 0 <= quantity <= line.quantity:
                raise ValidationError(f"Confirmed quantity for {line.name_snapshot} must be between 0 and {line.quantity}.")
            quantities[line.item_id] = quantity
    if not any(quantities.values()):
        raise ValidationError("Confirm at least one unit, or decline the order.")

    # Lock shared items in the same order even when customers list them differently.
    items = list(RentalItem.objects.select_for_update().filter(
        pk__in=quantities, region_id=order.region_id
    ).order_by("pk"))
    if len(items) != len(quantities):
        raise ValidationError("Some items are no longer in the order's region.")
    errors = []
    changes = []
    for item in items:
        requested = quantities[item.pk]
        if not requested:
            continue
        if not item.is_active:
            errors.append(f"{item.name} is inactive. This order cannot be confirmed.")
        elif item.available < requested:
            errors.append(
                f"Insufficient stock for {item.name}. Requested {requested}, available {item.available}."
            )
        changes.append({"item_id": item.pk, "before": item.available,
                        "quantity": requested, "after": item.available - requested})
    if errors:
        raise ValidationError(errors)
    for item in items:
        item.available -= quantities[item.pk]
        item.save(update_fields=["available", "updated_at"])
    for line in lines:
        line.confirmed_quantity = quantities[line.item_id]
        line.save(update_fields=["confirmed_quantity", "updated_at"])
    return changes


@transaction.atomic
def record_outcome(user, pk, status, reason, confirmed_quantities=None):
    order = get_object_or_404(RentalOrder.objects.select_for_update(), pk=pk)
    staff_region(user, "web.change_rentalorder", order.region_id)
    if status not in ("confirmed", "rejected") or order.status != "processing":
        raise ValidationError("Choose a pending order and a valid outcome.")
    if status == "rejected" and not reason.strip():
        raise ValidationError("Enter a decline reason.")
    changes = {"stock": _deduct_stock(order, confirmed_quantities)} if status == "confirmed" else {}
    order.status, order.reviewed_by, order.reviewed_at, order.reason = (
        status,
        user,
        timezone.now(),
        reason.strip(),
    )
    order.save(update_fields=["status", "reviewed_by", "reviewed_at", "reason", "updated_at"])
    audit(user, "rental." + status, order, **changes)
    outcome = "confirmed" if status == "confirmed" else "declined"
    message = f"Your rental order RNT-{order.pk} has been {outcome}."
    if status == "rejected":
        message += f" Reason: {order.reason}"
    notify(
        order.company, "rental_decision", f"rental:{order.pk}:{status}",
        f"Rental order {outcome}", message, "/extras",
    )
    return order


@api_view(["POST"])
@permission_classes([IsAdminUser])
def review(request, pk):
    state = serializers.ChoiceField(choices=["confirmed", "rejected"]).run_validation(
        request.data.get("status")
    )
    reason = serializers.CharField(max_length=1500, allow_blank=True).run_validation(
        request.data.get("reason", "")
    )
    quantities = None
    if "confirmed_quantities" in request.data:
        quantities = request.data["confirmed_quantities"]
        if isinstance(quantities, str):
            try:
                quantities = json.loads(quantities)
            except ValueError:
                raise ValidationError("Enter valid confirmed quantities.")
        if quantities is None:
            raise ValidationError("Enter confirmed quantities.")
    return Response(order_data(record_outcome(request.user, pk, state, reason, quantities)))


@api_view(["GET"])
@permission_classes([IsCustomer])
def rental_image(request, pk):
    company = request.user.customer_company
    item = get_object_or_404(RentalItem, pk=pk, region_id=company.region_id, is_active=True)
    if not item.image:
        raise Http404
    try:
        stream = item.image.open("rb")
        header = stream.read(12)
        stream.seek(0)
    except (FileNotFoundError, OSError):
        raise Http404
    content_type = (
        "image/png" if header.startswith(b"\x89PNG\r\n\x1a\n")
        else "image/jpeg" if header.startswith(b"\xff\xd8\xff")
        else "image/webp" if header[:4] == b"RIFF" and header[8:12] == b"WEBP" else None
    )
    if not content_type:
        stream.close()
        raise Http404
    response = FileResponse(stream, content_type=content_type)
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@api_view(["POST"])
@permission_classes([IsCustomer])
@transaction.atomic
def request_return(request, pk):
    company = request.user.customer_company
    order = get_object_or_404(RentalOrder.objects.select_for_update(), pk=pk, company=company)
    line_id = serializers.IntegerField(min_value=1).run_validation(request.data.get("line_id"))
    quantity = serializers.IntegerField(min_value=1).run_validation(request.data.get("quantity"))
    line = get_object_or_404(order.items.select_for_update(), pk=line_id)
    if order.status != "confirmed" or quantity > (line.confirmed_quantity or 0) - line.returned_quantity:
        raise ValidationError("Choose a quantity still rented.")
    if line.returns.filter(status="pending").exists():
        raise ValidationError("A return request for this item is already awaiting confirmation.")
    row = RentalReturn.objects.create(line=line, quantity=quantity, created_by=request.user)
    audit(request.user, "rental.return_requested", row, quantity=quantity)
    return Response(order_data(order), status=201)


@transaction.atomic
def record_return(user, pk, return_id, status, reason):
    order = get_object_or_404(RentalOrder.objects.select_for_update(), pk=pk)
    staff_region(user, "web.change_rentalorder", order.region_id)
    pending = get_object_or_404(RentalReturn.objects.select_for_update(), pk=return_id, line__order=order)
    if order.status != "confirmed" or pending.status != "pending" or status not in ("confirmed", "rejected"):
        raise ValidationError("Choose a pending return.")
    if status == "rejected" and not reason.strip():
        raise ValidationError("Enter a decline reason.")
    line = RentalOrderLine.objects.select_for_update().get(pk=pending.line_id)
    changes = {"quantity": pending.quantity}
    if status == "confirmed":
        if pending.quantity > (line.confirmed_quantity or 0) - line.returned_quantity:
            raise ValidationError("Returned quantity exceeds the remaining rental.")
        item = get_object_or_404(RentalItem.objects.select_for_update(), pk=line.item_id, region_id=order.region_id)
        before = item.available
        item.available += pending.quantity
        item.save(update_fields=["available", "updated_at"])
        line.returned_quantity += pending.quantity
        line.save(update_fields=["returned_quantity", "updated_at"])
        changes["stock"] = {"before": before, "after": item.available}
        if not order.items.filter(confirmed_quantity__gt=models.F("returned_quantity")).exists():
            order.status = "completed"
            order.completed_at = timezone.now()
            order.save(update_fields=["status", "completed_at", "updated_at"])
    pending.status, pending.reason, pending.reviewed_by, pending.reviewed_at = status, reason.strip(), user, timezone.now()
    pending.save(update_fields=["status", "reason", "reviewed_by", "reviewed_at", "updated_at"])
    audit(user, "rental.return_" + status, pending, **changes)
    notify(order.company, "rental_decision", f"rental-return:{pending.pk}:{status}",
           "Rental return " + status, f"{line.name_snapshot}: {pending.quantity} unit(s). {reason.strip()}", "/extras?view=orders")
    return order


@api_view(["POST"])
@permission_classes([IsAdminUser])
def review_return(request, pk):
    return_id = serializers.IntegerField(min_value=1).run_validation(request.data.get("return_id"))
    status = serializers.ChoiceField(choices=["confirmed", "rejected"]).run_validation(request.data.get("status"))
    reason = serializers.CharField(max_length=1500, allow_blank=True).run_validation(request.data.get("reason", ""))
    return Response(order_data(record_return(request.user, pk, return_id, status, reason)))
