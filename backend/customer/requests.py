from zoneinfo import ZoneInfo

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.decorators import api_view
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response

from web.models import Equipment, JobEquipment, ServiceAccess, ServiceJob
from .sharing import audit


def active_requests(company, equipment, restricted):
    from web.work_lifecycle import TERMINAL_JOBS, TERMINAL_MACHINES

    rows = JobEquipment.objects.filter(
        equipment_id__in=equipment, job__company=company, job__job_type="service",
        completed_at=None, job__is_historical_import=False,
    ).exclude(job__status__in=TERMINAL_JOBS).exclude(
        status__in=TERMINAL_MACHINES
    ).select_related("job").order_by("pk")
    result = []
    for row in rows:
        item = {"equipment": row.equipment_id, "id": row.pk}
        if not restricted:
            item.update(reference=row.reference, status=row.get_status_display(),
                        issue=row.reported_issue or row.job.description,
                        created=row.job.created_at)
        result.append(item)
    return result


class ServiceRequest(serializers.Serializer):
    reviewed_requests = serializers.ListField(
        child=serializers.IntegerField(min_value=1), default=list
    )
    site_id = serializers.IntegerField(min_value=1)
    equipment_ids = serializers.ListField(child=serializers.IntegerField(min_value=1), default=list)
    description = serializers.CharField(min_length=10, max_length=1000)
    preferred_date = serializers.DateField(required=False, allow_null=True)
    photo = serializers.ImageField(required=False, allow_null=True)

    def validate_photo(self, file):
        if file and (
            file.size > 5 * 1024 * 1024 or file.image.format not in {"JPEG", "PNG", "WEBP"}
        ):
            raise ValidationError("Choose a JPG, PNG or WebP of 5 MB or less.")
        return file


def suffix(index):
    result = ""
    while index:
        index, digit = divmod(index - 1, 26)
        result = chr(65 + digit) + result
    return result


@api_view(["GET", "POST"])
@transaction.atomic
def service_requests(request):
    grant = getattr(request.user, "service_access", None)
    company = getattr(request.user, "customer_company", None)
    if grant:
        grant = ServiceAccess.objects.select_for_update().get(pk=grant.pk)
        if (
            not grant.enabled
            or not request.auth
            or request.auth.get("access_version") != grant.token_version
        ):
            raise PermissionDenied("Service access has changed.")
        company = grant.company
    if not company or not company.is_active:
        raise PermissionDenied()
    sites = company.sites.filter(is_active=True, region__is_active=True)
    equipment = Equipment.objects.filter(company=company, current_site__in=sites, is_retired=False)
    if request.method == "GET":
        equipment = equipment.select_related("equipment_type").order_by("equipment_type__name", "pk")
        return Response(
            {
                "active_requests": active_requests(company, equipment, bool(grant)),
                "sites": [
                    {"id": s.pk, "name": s.name, "region": {"name": s.region.name}}
                    for s in sites.select_related("region").order_by("name")
                ],
                "equipment": [
                    {
                        "id": e.pk,
                        "site_id": e.current_site_id,
                        "label": str(e),
                        "asset": e.customer_asset_number,
                    }
                    for e in equipment
                ],
            }
        )
    form = ServiceRequest(data=request.data)
    # Browsers submit repeated equipment_ids entries for an optional photo.
    if hasattr(request.data, "getlist"):
        payload = {k: request.data[k] for k in request.data}
        payload["equipment_ids"] = request.data.getlist("equipment_ids") or request.data.getlist(
            "equipment_ids[]"
        )
        payload["reviewed_requests"] = request.data.getlist("reviewed_requests")
        form = ServiceRequest(data=payload)
    form.is_valid(raise_exception=True)
    v = form.validated_data
    site = get_object_or_404(sites, pk=v["site_id"])
    at_site = equipment.filter(current_site=site)
    ids = v["equipment_ids"]
    selected = at_site.select_related("equipment_type").select_for_update(of=("self",)).in_bulk(ids)
    if len(selected) != len(ids) or (not ids and at_site.exists()):
        raise ValidationError({"equipment_ids": "Select equipment from this site."})
    date = v.get("preferred_date")
    if date and date < timezone.localdate(timezone=ZoneInfo(site.region.timezone)):
        raise ValidationError({"preferred_date": "Choose today or a later date."})
    # Recheck after locking the selected equipment, including concurrent requests.
    active = active_requests(company, ids, bool(grant))
    if {item["id"] for item in active} - set(v["reviewed_requests"]):
        return Response({
            "message": "Review the active requests before reporting a different issue.",
            "errors": {"active_requests": active},
        }, status=409)
    job = ServiceJob.objects.create(
        company=company,
        site=site,
        region=site.region,
        job_type="service",
        description=v["description"],
        site_address_snapshot=site.address,
        requested_by=request.user,
        created_by=request.user,
        requested_date=date,
    )
    for i, pk in enumerate(ids, 1):
        e = selected[pk]
        JobEquipment.objects.create(
            job=job,
            equipment=e,
            suffix=suffix(i),
            reported_issue=job.description,
            created_by=request.user,
            equipment_snapshot={
                "equipment_type": e.equipment_type.name,
                **{
                    k: getattr(e, k)
                    for k in ("brand", "serial_number", "model_name", "customer_asset_number")
                },
            },
        )
    if v.get("photo"):
        job.request_photo = v["photo"]
        job.save(update_fields=["request_photo"])
    audit(request.user, "service.requested", job, company_id=company.pk, site_id=site.pk)
    return Response({"id": job.pk, "status": job.status}, status=201)
