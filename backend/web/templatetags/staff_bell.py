from django import template

from web.staff_inbox import summary

register = template.Library()
register.simple_tag(summary, name="staff_summary")
