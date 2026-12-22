"""Create linked drafts using the existing inspection and quotation workflows."""

from django.db import IntegrityError, transaction
from django.db.models import Max
from django.shortcuts import get_object_or_404
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAdminUser
from rest_framework.response import Response
from rest_framework.serializers import ValidationError

from customer.decisions import checked
from customer.ledger import staff_region
from customer.sharing import audit
from . import models as m
from .inspection_state import is_finalized_internal


def can_revise(user, source):
    if isinstance(source, m.InspectionReport):
        return (
            source.technician.user_id == user.pk
            and user.has_perms(("web.add_inspectionreport", "web.add_inspectionfinding"))
            and (
                is_finalized_internal(source)
                or (
                    source.purpose == m.InspectionReport.Purpose.CUSTOMER
                    and source.status in (m.DocumentStatus.PENDING, m.DocumentStatus.APPROVED)
                )
            )
        )
    return user.has_perms(("web.add_quotation", "web.add_quotationline")) and source.status in (
        m.Quotation.Status.SENT, m.Quotation.Status.REJECTED, m.Quotation.Status.EXPIRED,
    )


def copy_inspection(source, common):
    draft = checked(m.InspectionReport(
        **common, technician_id=source.technician_id, assignment_id=source.assignment_id,
        inspected_at=source.inspected_at, purpose=source.purpose, remarks=source.remarks,
    ))
    m.InspectionFinding.objects.bulk_create([
        m.InspectionFinding(
            report=draft, created_by=common["created_by"], component=row.component,
            part_number=row.part_number, condition=row.condition, proposed_action=row.proposed_action,
            description=row.description, quantity=row.quantity, display_order=row.display_order,
        )
        for row in source.findings.all()
    ])
    return draft


def copy_quotation(source, common):
    draft = checked(m.Quotation(
        **common, inspection_report_id=source.inspection_report_id, region_id=source.region_id,
        currency=source.currency, customer_summary=source.customer_summary,
        estimated_completion_text=source.estimated_completion_text, terms=source.terms,
        internal_notes=source.internal_notes, subtotal=source.subtotal, discount=source.discount,
        tax_amount=source.tax_amount, total=source.total,
    ))
    m.QuotationLine.objects.bulk_create([
        m.QuotationLine(
            quotation=draft, created_by=common["created_by"], finding_id=row.finding_id,
            category=row.category, description=row.description, quantity=row.quantity,
            internal_unit_cost=row.internal_unit_cost, unit_price=row.unit_price,
            line_total=row.line_total, display_order=row.display_order,
        )
        for row in source.lines.all()
    ])
    return draft


@api_view(["POST"])
@permission_classes([IsAdminUser])
@transaction.atomic
def create_revision(request, pk, *, model):
    machine_id = get_object_or_404(model.objects.values_list("job_equipment_id", flat=True), pk=pk)
    machine = get_object_or_404(m.JobEquipment.objects.select_for_update(), pk=machine_id)
    source = get_object_or_404(model.objects.select_for_update(), pk=pk, job_equipment=machine)
    staff_region(request.user, "web.change_" + model._meta.model_name, machine.job.region_id)
    if not can_revise(request.user, source):
        raise ValidationError("This record is unavailable for revision.")

    versions = model.objects.filter(job_equipment=machine)
    same_scope = versions
    copy = copy_quotation
    if model is m.InspectionReport:
        same_scope = versions.filter(purpose=source.purpose)
        copy = copy_inspection
    latest = same_scope.order_by("-version").first()
    if latest.pk != source.pk:
        if (
            latest.previous_version_id == source.pk and latest.status == "draft"
            and (
                model is m.Quotation
                or (latest.technician_id == source.technician_id and not is_finalized_internal(latest))
            )
        ):
            return Response({"id": latest.pk, "version": latest.version})
        raise ValidationError("Open the latest version to continue revising this record.")
    if versions.filter(previous_version=source).exists():
        raise ValidationError("This record already has a linked revision.")

    version = versions.aggregate(latest=Max("version"))["latest"] + 1
    try:
        with transaction.atomic():
            draft = copy(source, {
                "job_equipment": machine, "previous_version": source, "version": version,
                "created_by": request.user,
            })
    except IntegrityError as exc:
        raise ValidationError("A version was added at the same time. Reload and try again.") from exc
    audit(request.user, f"{model._meta.model_name}.revision_created", draft, previous_version_id=pk)
    return Response({"id": draft.pk, "version": version}, status=201)
