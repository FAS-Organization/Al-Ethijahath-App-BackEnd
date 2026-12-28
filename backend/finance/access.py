from django.core.exceptions import PermissionDenied
from django.db.models import Q
from web.models import JobEquipment
from .models import Expense


def employee_for(user):
    if not (user.is_authenticated and user.is_active and user.is_staff
            and user.account_status == "active"):
        return None
    employee = getattr(user, "employee", None)
    if not employee or not (employee.global_scope or employee.region_id):
        return None
    return employee


def is_manager(user):
    return bool(employee_for(user) and user.groups.filter(name="Manager").exists()
                and not user.groups.filter(name="Technician").exists())


def can_submit(user):
    employee = employee_for(user)
    # Require an explicit region for new claims, even if a global staff account exists.
    return bool(employee and employee.region_id
                and (user.groups.filter(name="Technician").exists()
                     or user.has_perm("finance.submit_staff_expense"))
                and not user.is_superuser and employee.region.is_active)


def require_manager(user):
    if not is_manager(user):
        raise PermissionDenied()
    return user.employee


def require_submit(user):
    if not can_submit(user):
        raise PermissionDenied()
    return user.employee


def manager_expenses(user):
    employee = require_manager(user)
    rows = Expense.objects.all()
    return rows if employee.global_scope else rows.filter(region_id=employee.region_id)


def own_expenses(user):
    employee = require_submit(user)
    # Historical own expenses remain visible to their owner after a region change.
    return Expense.objects.filter(employee=employee)


def readable_expenses(user):
    if is_manager(user):
        return manager_expenses(user)
    return own_expenses(user)


def eligible_jobs(user, existing=None):
    employee = require_submit(user)
    allowed = Q(assignments__technician=employee, assignments__status__in=["accepted", "completed"])
    if existing and existing.job_equipment_id and existing.region_id == employee.region_id:
        allowed |= Q(pk=existing.job_equipment_id)
    return JobEquipment.objects.filter(allowed, job__region_id=employee.region_id).distinct()
