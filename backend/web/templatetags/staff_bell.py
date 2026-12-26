from django import template

register = template.Library()


@register.simple_tag(name="staff_summary")
def staff_summary(request):
    # Import on render; Unfold initializes its widget templates before admin
    # autodiscovery, so importing staff_inbox at module load is circular.
    from web.staff_inbox import summary

    if not hasattr(request, "_staff_bell_summary"):
        request._staff_bell_summary = summary(request)
    return request._staff_bell_summary
