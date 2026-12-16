from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAdminUser
from rest_framework.response import Response

from web.models import RentalItem, RentalOrder, RentalOrderLine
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
        "items": [
            {"id": r.item.code, "name": r.name_snapshot, "quantity": r.quantity}
            for r in order.items.all()
        ],
    }


@api_view(["GET", "POST"])
@permission_classes([IsCustomer])
@transaction.atomic
def rentals(request):
    company = request.user.customer_company
    items = RentalItem.objects.filter(region_id=company.region_id, is_active=True, available__gt=0)
    if request.method == "GET":
        orders = company.rental_orders.prefetch_related("items__item").order_by("-pk")
        return Response(
            {
                "items": [
                    {
                        "id": i.code,
                        "name": i.name,
                        "icon": i.icon,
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


def _deduct_stock(order):
    """Called with the pending order locked inside record_outcome's transaction."""
    quantities = dict(order.items.select_for_update().order_by("item_id").values_list(
        "item_id", "quantity"
    ))
    if not quantities:
        raise ValidationError("An empty rental order cannot be confirmed.")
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
    return changes


@transaction.atomic
def record_outcome(user, pk, status, reason):
    order = get_object_or_404(RentalOrder.objects.select_for_update(), pk=pk)
    staff_region(user, "web.change_rentalorder", order.region_id)
    if status not in ("confirmed", "rejected") or order.status != "processing":
        raise ValidationError("Choose a pending order and a valid outcome.")
    if status == "rejected" and not reason.strip():
        raise ValidationError("Enter a decline reason.")
    changes = {"stock": _deduct_stock(order)} if status == "confirmed" else {}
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
    return Response(order_data(record_outcome(request.user, pk, state, reason)))
