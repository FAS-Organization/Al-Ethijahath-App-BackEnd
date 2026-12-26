from django.contrib import admin
from django.conf import settings
from django.urls import include, path

from web import dispatch, operations, repair_inspection, staff_files, staff_forms
from web import staff_inbox, staff_maintenance, visit_attendance
from web.publication import publish_view
from customer import decisions, schedule
from customer.ledger import issue_credit_note
from customer.rentals import review as rental_review

urlpatterns = [
    path("admin/portal/visit-attendance/", admin.site.admin_view(visit_attendance.record),
         name="staff-visit-attendance"),
    path("admin/portal/amc-overdue/<int:pk>/", admin.site.admin_view(staff_maintenance.overdue),
         name="staff-amc-overdue"),
    path("admin/portal/amc-plan/<int:pk>/<str:due>/", admin.site.admin_view(staff_maintenance.plan),
         name="staff-amc-plan"),
    path("admin/portal/notifications/", admin.site.admin_view(staff_inbox.inbox),
         name="staff-inbox"),
    path("admin/portal/notifications/preview/", admin.site.admin_view(staff_inbox.preview),
         name="staff-inbox-preview"),
    path("api/v1/staff/services/<int:pk>/assign/", dispatch.assign),
    path("api/v1/staff/services/<int:pk>/progress/", dispatch.progress),
    path("api/v1/staff/assignments/<int:pk>/respond/", dispatch.respond),
    path(
        "admin/repair-inspection/<int:pk>/",
        admin.site.admin_view(repair_inspection.view),
        name="portal-repair-inspection",
    ),
    path(
        "admin/repair-inspection/<int:pk>/pdf/",
        admin.site.admin_view(repair_inspection.view),
        {"pdf": True},
        name="portal-repair-inspection-pdf",
    ),
    path(
        "admin/appointment-overlap/",
        admin.site.admin_view(staff_forms.appointment_overlap),
        name="portal-appointment-overlap",
    ),
    path(
        "admin/portal-files/<slug:kind>/<int:pk>/<slug:field>/",
        admin.site.admin_view(staff_files.download),
        name="portal-staff-file",
    ),
    path(
        "admin/portal/<slug:task>/<int:pk>/",
        admin.site.admin_view(staff_forms.workflow),
        name="portal-workflow",
    ),
    path("api/v1/staff/reports/<str:kind>/<int:pk>/submit/", operations.submit_report),
    path("api/v1/staff/billing/<str:kind>/<int:pk>/void/", operations.void_entry),
    path("api/v1/staff/billing/<str:kind>/<int:pk>/issue/", operations.issue),
    path("api/v1/staff/invoices/<int:pk>/payments/", operations.record_payment),
    path("api/v1/staff/documents/<str:kind>/<int:pk>/publish/", publish_view),
    path(
        "api/v1/staff/reports/<str:kind>/<int:pk>/technician-signature/",
        decisions.technician_signature,
    ),
    path("api/v1/staff/reports/<str:kind>/<int:pk>/tablet-approval/", decisions.tablet),
    path("api/v1/staff/reports/email-returns/<int:pk>/verify/", decisions.verify_return),
    path("api/v1/staff/quotations/<int:pk>/verify-reply/", decisions.verify_reply),
    path("api/v1/staff/reschedules/<int:pk>/review/", schedule.review),
    path("api/v1/staff/rentals/<int:pk>/review/", rental_review),
    path("api/v1/staff/invoices/<int:pk>/credit-notes/", issue_credit_note),
    path("admin/", admin.site.urls),
    path("api/v1/auth/", include("accounts.urls")),
    path("api/v1/customer/", include("customer.urls")),
]

if settings.STAFF_UNFOLD_ENABLED:
    from web import staff_dashboard

    urlpatterns.insert(0, path(
        "admin/workspace/service/<int:pk>/",
        admin.site.admin_view(staff_dashboard.workspace),
        name="staff-service-workspace",
    ))
