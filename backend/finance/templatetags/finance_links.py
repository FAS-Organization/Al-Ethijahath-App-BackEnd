from django import template
from finance.access import can_submit, is_manager

register = template.Library()


@register.simple_tag
def finance_access(request):
    return {"manager": is_manager(request.user), "submit": can_submit(request.user)}
