"""Shared UTC datetime form fields for staff and model admin screens."""

from datetime import timezone as datetime_timezone

from django import forms
from django.db.models import DateTimeField
from django.utils import timezone


class UTCDateTimeField(forms.DateTimeField):
    """Use native date/time controls while preserving the admin's UTC convention."""

    def __init__(self, *, label, **kwargs):
        super().__init__(
            label=f"{label} (UTC)",
            widget=forms.DateTimeInput(
                format="%Y-%m-%dT%H:%M:%S",
                attrs={"type": "datetime-local", "step": "1"},
            ),
            **kwargs,
        )

    def prepare_value(self, value):
        with timezone.override(datetime_timezone.utc):
            return super().prepare_value(value)

    def to_python(self, value):
        with timezone.override(datetime_timezone.utc):
            return super().to_python(value)


class UTCDateTimeAdminMixin:
    """Use the same picker for editable model datetime fields in Admin."""

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if isinstance(db_field, DateTimeField):
            return db_field.formfield(form_class=UTCDateTimeField, **kwargs)
        return super().formfield_for_dbfield(db_field, request, **kwargs)
