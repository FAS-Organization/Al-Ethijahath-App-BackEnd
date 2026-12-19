from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from web.models import ContactPreferences, Notification, NotificationDelivery, RescheduleRequest
from .pending_actions import customer_actions, notice_action_key
from .permissions import IsCustomer


def category(event):
    if event.startswith(("payment_", "invoice_")) or event == "credit_issued":
        return "billing"
    if event.startswith("quotation_"):
        return "quotations"
    if event.startswith("report_") or event == "amc_summary":
        return "reports"
    if event in ("upcoming_service", "reschedule_decision", "appointment_scheduled", "visit_changed"):
        return "schedule"
    return "services"


def can_email(c, event):
    if event in ("quotation_sent", "report_approval"):
        return True
    prefs = getattr(c, "preferences", None) or ContactPreferences()
    topic = {"billing": "payments", "quotations": "quotations"}.get(category(event), "visits")
    return prefs.email and getattr(prefs, topic)


def notify(c, event, key, title, message, destination, **related):
    if not c.is_active or not c.account_holder.is_active:
        return None
    note, _ = Notification.objects.get_or_create(
        recipient=c.account_holder,
        event_key=key,
        defaults={
            "event_type": event,
            "title": title,
            "message": message,
            "destination_path": destination,
            **related,
        },
    )
    if can_email(c, event):
        NotificationDelivery.objects.get_or_create(
            notification=note, channel="email", defaults={"destination": c.account_holder.email}
        )
    return note


def notices_for(c, actions=None):
    actions = customer_actions(c) if actions is None else actions
    seen = set()
    result = []
    notes = list(c.account_holder.notifications.exclude(event_key__startswith="staff:").select_related(
        "document", "invoice__job__site",
        "quotation__job_equipment__job__site",
        "appointment__job_equipment__job__site", "appointment__job_equipment__equipment",
        "job_equipment__job__site",
    ).order_by("-created_at", "-pk"))
    # Older notes stored a generic maintenance URL. Resolve their exact request
    # in one scoped query and keep their original text, read state and event key.
    request_ids = {
        key[1] for n in notes if n.event_type == "reschedule_decision"
        if (key := notice_action_key(n))
    }
    request_targets = dict(RescheduleRequest.objects.filter(
        pk__in=request_ids,
        appointment__job_equipment__job__company=c,
        appointment__job_equipment__equipment__company=c,
    ).values_list("pk", "appointment_id"))
    for n in notes:
        ref, site, action = "", "", False
        machine = n.job_equipment
        if n.invoice_id:
            if n.invoice.company_id != c.pk or n.invoice.status == "draft":
                continue
            ref, site = n.invoice.number, n.invoice.job.site.name
        if n.quotation_id:
            machine = n.quotation.job_equipment
            if n.quotation.status == "draft":
                continue
            ref = n.quotation.number
        if n.appointment_id:
            machine = n.appointment.job_equipment
        if machine:
            if machine.job.company_id != c.pk:
                continue
            ref, site = ref or machine.reference, machine.job.site.name
        key = notice_action_key(n)
        destination = n.destination_path
        # Revisions can share a number. Resolve historical notices without rewriting them.
        if n.quotation_id and category(n.event_type) == "quotations":
            destination = f"/quotations?quotation={n.quotation_id}"
        if category(n.event_type) == "schedule":
            destination = "/maintenance?tab=schedule"
            if n.appointment_id and n.appointment.job_equipment.equipment.company_id == c.pk:
                destination = f"/maintenance?appointment={n.appointment_id}"
                if (n.event_type == "reschedule_decision" and key
                        and request_targets.get(key[1]) == n.appointment_id):
                    destination = f"/maintenance?request={key[1]}"
        record = actions.get(key)
        action = bool(record and key not in seen and record.get("event_key", n.event_key) == n.event_key)
        if action:
            seen.add(key)
        result.append(
            {
                "id": n.pk,
                "title": n.title,
                "message": n.message,
                "event_type": n.event_type,
                "category": category(n.event_type),
                "read_at": n.read_at,
                "created_at": n.created_at,
                "site": site,
                "reference": ref,
                "priority": "high" if action else "normal",
                "requires_action": action,
                "destination_path": destination,
                "action_label": "View details",
            }
        )
    return result


@api_view(["GET", "POST"])
@permission_classes([IsCustomer])
def notifications(request, pk=None):
    c = request.user.customer_company
    if request.method == "POST":
        read = serializers.BooleanField().run_validation(request.data.get("read", True))
        rows = request.user.notifications.exclude(event_key__startswith="staff:")
        if pk:
            n = get_object_or_404(rows, pk=pk)
            if bool(n.read_at) != read:
                n.read_at = timezone.now() if read else None
                n.save(update_fields=["read_at", "updated_at"])
        elif read:
            rows.filter(read_at=None).update(read_at=timezone.now())
        else:
            raise serializers.ValidationError("Choose an individual notification to mark unread.")
    actions = customer_actions(c)
    items = notices_for(c, actions)
    return Response(
        {"notifications": items, "pending_actions": list(actions.values()), "unread_count": sum(n["read_at"] is None for n in items)}
    )
