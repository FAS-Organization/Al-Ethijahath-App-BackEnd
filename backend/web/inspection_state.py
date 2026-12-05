from django.db.models import Q

from . import models as m


# Internal reinspections use the existing timestamp to mark finalization.
# Their stored status stays draft because they skip customer approval.
FINALIZED_INTERNAL = Q(
    purpose=m.InspectionReport.Purpose.INTERNAL,
    status=m.DocumentStatus.DRAFT,
    finalized_at__isnull=False,
)


def is_finalized_internal(report):
    return (
        report.purpose == m.InspectionReport.Purpose.INTERNAL
        and report.status == m.DocumentStatus.DRAFT
        and report.finalized_at is not None
    )


def inspection_status_label(report):
    return "Finalized" if is_finalized_internal(report) else report.get_status_display()
