from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views.decorators.http import require_safe

from . import models as m
from .admin_labels import machine_description
from .portal_admin import scoped
from .staff_files import file_response


def approved_inspection(user, assignment):
    if (
        assignment.purpose != m.JobAssignment.Purpose.REPAIR
        or assignment.status != m.JobAssignment.Status.ACCEPTED
        or assignment.technician.user_id != user.pk
        or not user.has_perms(("web.view_jobassignment", "web.view_inspectionreport"))
    ):
        return None

    return m.InspectionReport.objects.filter(
        job_equipment_id=assignment.job_equipment_id,
        purpose=m.InspectionReport.Purpose.CUSTOMER,
        quotations__job_equipment_id=assignment.job_equipment_id,
        quotations__status=m.Quotation.Status.APPROVED,
    ).filter(
        Q(status=m.DocumentStatus.APPROVED)
        | Q(
            status=m.DocumentStatus.SUPERSEDED,
            approvals__signer_role="customer", approvals__decision="approved",
        )
    ).first()


@require_safe
def view(request, pk, *, pdf=False):
    user = request.user
    if not user.has_perms(("web.view_jobassignment", "web.view_inspectionreport")):
        raise PermissionDenied()
    assignment = get_object_or_404(
        scoped(m.JobAssignment.objects.all(), user).select_related("technician", "job_equipment"),
        pk=pk,
    )
    report = approved_inspection(user, assignment)
    if report is None:
        raise Http404

    document = None
    if user.has_perm("web.view_generateddocument"):
        document = report.pdfs.filter(
            status="ready", visibility=m.Visibility.CUSTOMER,
            data_snapshot__source_status=m.DocumentStatus.APPROVED,
        ).exclude(file="").order_by("-pk").first()
    if pdf:
        if document is None:
            raise Http404
        return file_response(document.file, "Approved inspection")

    return render(request, "admin/repair_inspection.html", {
        **admin.site.each_context(request),
        "title": "Approved inspection report",
        "report": report,
        "machine_context": machine_description(report.job_equipment),
        "assignment": assignment,
        "assignment_url": reverse("admin:web_jobassignment_change", args=[pk]),
        "findings": report.findings.all() if user.has_perm("web.view_inspectionfinding") else None,
        "pdf_url": reverse("portal-repair-inspection-pdf", args=[pk]) if document else None,
    })
