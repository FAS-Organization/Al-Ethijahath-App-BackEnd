"""Dependent Django admin choices. Always narrow the form's existing scoped querysets."""
from decimal import Decimal, InvalidOperation

from django import forms
from django.db.models import Q

from . import models as m
from .amc_eligibility import coverage_rows, for_job


# Child field, then the fields that determine its choices, in dependency order.
DEPENDENCIES = {
    m.CustomerSite: {"region": ("company",)},
    m.ServiceJob: {"company": ("job_type", "requested_date"),
                   "site": ("company", "job_type", "requested_date"), "region": ("site",)},
    m.Equipment: {"current_site": ("company",)},
    m.AMCEquipmentCoverage: {"equipment": ("contract",)},
    m.JobEquipment: {"equipment": ("job",), "amc_coverage": ("equipment", "job")},
    m.InspectionReport: {"assignment": ("job_equipment", "technician")},
    m.JobCompletionCard: {"assignment": ("job_equipment", "technician"),
                          "previous_version": ("job_equipment", "version")},
    m.ServiceAppointment: {
        "assignment": ("job_equipment", "purpose"),
        "technician": ("assignment", "job_equipment", "purpose"),
    },
    m.Quotation: {
        "region": ("job_equipment",), "currency": ("job_equipment",),
        "previous_version": ("job_equipment", "version"),
    },
    m.CompletionWorkItem: {"finding": ("card",)},
    m.ServiceAttachment: {
        "update": ("job_equipment",),
        "finding": ("job_equipment",),
        "completion_card": ("job_equipment",),
    },
    m.InternalPurchaseReport: {
        "inspection_report": ("job_equipment",),
        "assignment": ("job_equipment",),
        "technician": ("assignment",),
        "reconciled_quotation": ("job_equipment",),
    },
    m.InternalPurchaseReportLine: {
        "finding": ("report",),
        "previous_line": ("report",),
    },
    m.QuotationLine: {"finding": ("quotation",)},
    m.Invoice: {
        "job": ("company",),
        "region": ("job",),
        "currency": ("job",),
    },
    m.InvoiceLine: {"job_equipment": ("invoice",), "quotation_line": ("job_equipment", "invoice")},
    m.PendingServiceCharge: {"invoice_line": ("job_equipment", "amount")},
    m.EmailApprovalSubmission: {
        "signing_user": ("source_document",), "customer_approver": ("source_document",)
    },
}


def source_region_id(source):
    if isinstance(source, m.JobEquipment):
        return source.job.region_id
    return source.region_id


def appointment_technicians(rows, machine):
    rows = rows.filter(
        user__is_staff=True, user__is_active=True, user__groups__name="Technician",
    )
    if machine is not None:
        rows = rows.filter(region_id=machine.job.region_id)
    return rows.distinct()


def eligible(model, child, rows, parents, instance):
    first = parents[0]
    if model is m.ServiceJob and child == "company":
        kind, date = parents
        if kind == "amc":
            return rows.filter(pk__in=coverage_rows(date).values("contract__company_id"))
        return rows
    if model is m.ServiceJob and child == "site":
        company, kind, date = parents
        rows = rows.filter(company=company, is_active=True)
        if kind == "amc":
            rows = rows.filter(pk__in=coverage_rows(date, region=company.region).filter(
                contract__company=company,
            ).values("equipment__current_site_id"))
        return rows
    if model is m.Invoice and child == "job":
        return rows.filter(company_id=first.pk).exclude(status=m.ServiceJob.Status.CANCELLED)
    if model is m.CustomerSite:
        return rows.filter(pk=first.region_id) if first.region_id else rows
    if model in (m.ServiceJob, m.Invoice, m.Quotation) and child == "region":
        return rows.filter(pk=source_region_id(first))
    if model is m.CompletionWorkItem:
        return rows.filter(report__job_equipment_id=first.job_equipment_id)
    if model is m.ServiceAttachment:
        if child == "finding":
            return rows.filter(report__job_equipment=first)
        return rows.filter(job_equipment=first)
    if child in ("site", "current_site", "equipment"):
        company_id = first.company_id if child == "equipment" else first.pk
        rows = rows.filter(company_id=company_id)
        if model is m.JobEquipment:
            rows = rows.filter(current_site_id=first.site_id, is_retired=False)
            if first.job_type == "amc":
                rows = rows.filter(pk__in=for_job(first).values("equipment_id"))
            return rows
        if model in (m.ServiceJob, m.Equipment):
            return rows.filter(is_active=True)
        return rows
    if model in (m.InspectionReport, m.JobCompletionCard, m.Quotation) and child == "previous_version":
        try:
            version = int(parents[1])
        except (TypeError, ValueError, OverflowError):
            return rows.none()
        if not 1 < version <= 2147483647:
            return rows.none()
        rows = rows.filter(
            job_equipment=first, version__lt=version, next_version__isnull=True,
        ).exclude(pk=instance.pk)
        if model is m.Quotation:
            rows = rows.exclude(status=m.Quotation.Status.APPROVED)
        return rows
    if child == "amc_coverage":
        rows = rows.filter(equipment=first, is_active=True)
        job = parents[1]
        if job.job_type == "amc":
            rows = rows.filter(pk__in=for_job(job).filter(equipment=first).values("pk"))
        return rows
    if model in (m.InspectionReport, m.JobCompletionCard):
        purpose = "inspection" if model is m.InspectionReport else "repair"
        rows = rows.filter(job_equipment=first, purpose=purpose)
        if len(parents) == 2:
            rows = rows.filter(technician=parents[1])
        return rows
    if model is m.InternalPurchaseReport:
        rows = rows.filter(job_equipment=first)
        if child == "assignment":
            return rows.filter(purpose=m.JobAssignment.Purpose.INSPECTION)
        if child == "reconciled_quotation":
            return rows.filter(status=m.Quotation.Status.APPROVED)
        return rows
    if model is m.InternalPurchaseReportLine and child == "previous_line":
        return rows.filter(report_id=first.previous_version_id)
    if child == "assignment":
        purpose = "inspection" if parents[1] == "inspection" else "repair"
        return rows.filter(
            job_equipment=first, purpose=purpose,
            status__in=(m.JobAssignment.Status.PENDING, m.JobAssignment.Status.ACCEPTED),
            technician__in=appointment_technicians(m.EmployeeProfile.objects.all(), first),
        )
    if child == "finding":
        return rows.filter(report_id=first.inspection_report_id)
    if child == "job_equipment":
        return rows.filter(job_id=first.job_id)
    if child == "quotation_line":
        from .invoice_sources import unbilled_sources
        invoice = parents[1]
        if first.job_id != invoice.job_id:
            return rows.none()
        return unbilled_sources(
            rows.filter(quotation__job_equipment=first, quotation__region_id=invoice.region_id,
                        quotation__currency=invoice.currency),
            current_line_id=instance.pk,
        )
    if child == "invoice_line":
        try:
            amount = Decimal(str(parents[1]))
            if not amount.is_finite() or abs(amount) >= 10**14:
                return rows.none()
        except (InvalidOperation, ValueError):
            return rows.none()
        return rows.filter(job_equipment=first, invoice__status="issued", line_total=amount).filter(
            Q(pendingservicecharge__isnull=True) | Q(pk=instance.invoice_line_id)
        )
    source = first.inspection_report or first.completion_card
    if source is None:
        return rows.none()
    company = source.job_equipment.job.company
    if child == "signing_user":
        return rows.filter(pk=company.account_holder_id)
    rows = rows.filter(company=company)
    return rows.filter(is_active=True) if instance._state.adding else rows


def dependent_form(base, model, request):
    rules = DEPENDENCIES[model]
    if model in (m.InspectionReport, m.JobCompletionCard) and (
        request.user.is_superuser or not request.user.groups.filter(name="Technician").exists()
    ):
        rules = {"assignment": ("job_equipment",), "technician": ("assignment",)}

    if model in (m.InspectionReport, m.JobCompletionCard):
        rules = {**rules, "previous_version": ("job_equipment", "version")}

    class RelatedForm(base):
        class Media:
            js = ("web/related-choices.js",)

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            if model is m.EmailApprovalSubmission and "source_document" in self.fields:
                field = self.fields["source_document"]
                allowed = Q(status="ready") & (
                    Q(inspection_report__purpose="customer") | Q(completion_card__isnull=False)
                )
                field.queryset = field.queryset.filter(allowed | Q(pk=self.instance.source_document_id))

            if model is m.Quotation and {"job_equipment", "inspection_report"} <= self.fields.keys():
                machines = self.fields["job_equipment"]
                eligible_reports = self.fields["inspection_report"].queryset
                machines.queryset = machines.queryset.filter(
                    Q(pk__in=eligible_reports.values("job_equipment_id"))
                    | Q(pk=self.instance.job_equipment_id)
                )

            for child, names in rules.items():
                if child not in self.fields or any(name not in self.fields for name in names):
                    continue
                field = self.fields[child]
                widget = getattr(field.widget, "widget", field.widget)
                widget.attrs["data-depends-on"] = " ".join(names)
                if child in ("region", "currency"):
                    widget.attrs["data-select-sole"] = "yes"
                parents = []
                for name in names:
                    parent = self.fields[name]
                    value = self[name].value()
                    if not self.is_bound:
                        value = request.GET.get("choice_" + name, value)
                    if isinstance(parent, forms.ModelChoiceField):
                        try:
                            value = parent.queryset.filter(pk=value).first() if value else None
                        except (ValueError, TypeError, OverflowError):
                            value = None
                    elif isinstance(parent, forms.DateField):
                        try:
                            value = parent.to_python(value)
                        except forms.ValidationError:
                            value = None
                    parents.append(value)
                if model is m.JobEquipment and child == "amc_coverage" and parents[1]:
                    if parents[1].job_type == "amc":
                        widget.attrs["data-select-sole"] = "yes"
                if child == "technician":
                    assignment = parents[0]
                    if model is m.ServiceAppointment:
                        _, machine, purpose = parents
                        rows = field.queryset
                        choices = appointment_technicians(rows, machine)
                        if assignment is not None:
                            choices = choices.filter(pk=assignment.technician_id)
                            widget.attrs["data-select-sole"] = "yes"
                        # Retain a saved technician only for the same appointment context.
                        if (
                            self.instance.technician_id
                            and self.instance.job_equipment_id == getattr(machine, "pk", None)
                            and self.instance.assignment_id == getattr(assignment, "pk", None)
                            and self.instance.purpose == purpose
                        ):
                            choices = rows.filter(
                                Q(pk__in=choices.values("pk")) | Q(pk=self.instance.technician_id)
                            )
                        field.queryset = choices
                    elif assignment is not None:
                        field.queryset = field.queryset.filter(pk=assignment.technician_id)
                        widget.attrs["data-select-sole"] = "yes"
                    elif model is m.InternalPurchaseReport:
                        field.queryset = field.queryset.none()
                    continue

                if model in (m.Invoice, m.Quotation) and child == "currency":
                    source = parents[0]
                    currency = None
                    if source is not None:
                        currency = self.fields["region"].queryset.filter(
                            pk=source_region_id(source)
                        ).values_list("currency", flat=True).first()
                    currencies = {currency}
                    if (
                        model is m.Quotation
                        and not self.is_bound
                        and source is not None
                        and source.pk == self.instance.job_equipment_id
                    ):
                        currencies.add(self.instance.currency)
                    field.choices = [
                        (value, label)
                        for value, label in field.choices
                        if not value or value in currencies
                    ]
                    continue

                rows = field.queryset
                optional = {"job_type", "requested_date"} if model is m.ServiceJob else set()
                choices = (eligible(model, child, rows, parents, self.instance)
                           if all(name in optional or (p is not None and p != "")
                                  for name, p in zip(names, parents)) else rows.none())
                # When reopening a record, retain an older selection within the user's scope.
                saved = getattr(self.instance, child + "_id", None)
                def original_value(name):
                    return getattr(self.instance, self.instance._meta.get_field(name).attname)

                same_parents = all(
                    str(original_value(name) or "") == str(getattr(value, "pk", value) or "")
                    for name, value in zip(names, parents)
                )
                if saved and same_parents:
                    choices = rows.filter(Q(pk__in=choices.values("pk")) | Q(pk=saved))
                field.queryset = choices
                if (model is m.JobEquipment and child == "amc_coverage"
                        and widget.attrs.get("data-select-sole") and not self.is_bound
                        and self.instance._state.adding and not self[child].value()):
                    ids = list(choices.values_list("pk", flat=True)[:2])
                    if len(ids) == 1:
                        self.initial[child] = ids[0]

    if "technician" in rules and {"assignment", "technician"} <= RelatedForm.base_fields.keys():
        fields = {}
        for name, field in RelatedForm.base_fields.items():
            if name == "technician":
                fields["assignment"] = RelatedForm.base_fields["assignment"]
            if name != "assignment":
                fields[name] = field
        RelatedForm.base_fields = fields

    return RelatedForm
