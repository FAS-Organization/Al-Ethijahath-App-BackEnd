from django.contrib import admin
from django.urls import path
from . import views

app_name = "finance"

urlpatterns = [
    path("", admin.site.admin_view(views.overview), name="overview"),
    path("my-expenses/", admin.site.admin_view(views.my_expenses), name="my_expenses"),
    path("my-expenses/new/", admin.site.admin_view(views.new_expense), name="new"),
    path("approvals/", admin.site.admin_view(views.approvals), name="approvals"),
    path("reimbursements/", admin.site.admin_view(views.reimbursements), name="reimbursements"),
    path("expenses/<int:pk>/", admin.site.admin_view(views.detail), name="detail"),
    path(
        "expenses/<int:pk>/correct/",
        admin.site.admin_view(views.correct),
        name="correct",
    ),
    path(
        "expenses/<int:pk>/receipts/<int:receipt_id>/",
        admin.site.admin_view(views.receipt),
        name="receipt",
    ),
]

from . import workspace

for route, fn, name in [
    ("workspace/", workspace.desk, "desk"),
    ("updates/", workspace.updates, "updates"),
    ("vehicles/", workspace.vehicles, "vehicles"),
    ("region/<int:region_id>/", workspace.report, "report"),
    ("region/<int:region_id>/new/<slug:kind>/", workspace.create, "create"),
    ("region/<int:region_id>/vehicles/", workspace.vehicles, "fleet"),
    ("region/<int:region_id>/vehicles/<int:pk>/", workspace.vehicles, "manage_vehicle"),
    ("region/<int:region_id>/categories/", workspace.category, "category"),
    ("review/<int:pk>/", workspace.snapshot, "snapshot"),
    ("evidence/<int:pk>/", workspace.file, "proof"),
]:
    urlpatterns.append(path(route, admin.site.admin_view(fn), name=name))

from . import panel

urlpatterns += [
    path("alerts/", admin.site.admin_view(panel.inbox), name="alerts"),
    path(
        "region/<int:region_id>/controls/",
        admin.site.admin_view(panel.controls),
        name="controls",
    ),
    path(
        "region/<int:region_id>/salary/<int:pk>/",
        admin.site.admin_view(panel.review),
        {"mode": "correct"},
        name="salary",
    ),
    path(
        "region/<int:region_id>/proposal/<int:pk>/",
        admin.site.admin_view(panel.review),
        {"mode": "proposal"},
        name="proposal",
    ),
    path("archive/<int:pk>/", admin.site.admin_view(panel.archive), name="archive"),
]
from .compare import compare

urlpatterns.append(
    path(
        "region/<int:region_id>/compare/",
        admin.site.admin_view(compare),
        name="compare",
    )
)
