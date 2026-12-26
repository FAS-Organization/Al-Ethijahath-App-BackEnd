from django.contrib import admin, messages
from django import forms
from django.contrib.auth.admin import UserAdmin
from django.contrib.auth.forms import UserChangeForm, UserCreationForm
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.db import transaction
from django.urls import reverse
from django.utils.html import format_html

from .models import CustomerCompany, User

from . import models
from .admin_fields import UTCDateTimeAdminMixin
from .portal_admin import ADMIN_CLASSES, ScopedAdmin, SuperuserManagement, Group, GroupAdmin, StaffModelAdmin

# Custom user forms: our User uses email instead of username.
class CustomUserCreationForm(UserCreationForm):
    class Meta(UserCreationForm.Meta):
        model = models.User
        fields = ("email",)


class CustomUserChangeForm(UserChangeForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "password" in self.fields:
            password = self["password"]
            # The read-only password widget has no label target, so the admin
            # template skips the help ID that the widget still references.
            if password.auto_id and password.help_text and not password.id_for_label:
                password.help_text = format_html(
                    '<span id="{}_helptext">{}</span>', password.auto_id, password.help_text
                )

    class Meta(UserChangeForm.Meta):
        model = models.User
        fields = "__all__"


@admin.register(models.User)
class CustomUserAdmin(SuperuserManagement, UTCDateTimeAdminMixin, UserAdmin, StaffModelAdmin):
    add_form = CustomUserCreationForm
    form = CustomUserChangeForm
    model = models.User

    ordering = ("email",)
    search_fields = ("email", "first_name", "last_name")
    list_display = (
        "email",
        "first_name",
        "last_name",
        "account_status",
        "is_active",
        "is_staff",
        "employee_setup",
    )
    list_select_related = ("employee",)

    @staticmethod
    def needs_profile(user):
        return (
            user.is_active and user.is_staff and not user.is_superuser
            and not hasattr(user, "employee")
        )

    @admin.display(description="Employee profile")
    def employee_setup(self, obj):
        if not obj.is_staff or obj.is_superuser or not obj.is_active:
            return None
        if not self.needs_profile(obj):
            return "Created"
        url = reverse("admin:web_employeeprofile_add", query={"user": obj.pk})
        return format_html('<a href="{}">Create employee profile</a>', url)

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        user = form.instance
        if self.needs_profile(user):
            self.message_user(
                request,
                format_html(
                    "Next step for {}: {} to set up regional access and notifications.",
                    user.email, self.employee_setup(user),
                ),
                level=messages.WARNING,
            )

    list_filter = ("account_status", "is_active", "is_staff")

    fieldsets = (
        (None, {
            "fields": ("email", "password"),
        }),
        ("Personal information", {
            "fields": (
                "first_name",
                "last_name",
                "phone",
                "preferred_language",
                "timezone",
            ),
        }),
        ("Account and permissions", {
            "fields": (
                "account_status",
                "is_active",
                "is_staff",
                "is_superuser",
                "groups",
                "user_permissions",
            ),
        }),
        ("Dates", {
            "fields": ("last_login", "date_joined"),
        }),
    )

    add_fieldsets = (
        (None, {
            "classes": ("wide",),
            "fields": (
                "email",
                "first_name",
                "last_name",
                "password1",
                "password2",
                "account_status",
                "is_active",
                "is_staff",
            ),
        }),
    )


# Basic registration for initial local development.
for model in [
    models.Region,
    models.EmployeeProfile,
    models.CustomerCompany,
    models.CustomerSite,
    models.DocumentNumberSequence,
    models.Equipment,
    models.EquipmentType,
    models.AMCContract,
    models.AMCEquipmentCoverage,
    models.ServiceJob,
    models.JobEquipment,
    models.ServiceAppointment,
    models.RescheduleRequest,
    models.ServiceUpdate,
    models.InspectionReport,
    models.InspectionFinding,
    models.JobCompletionCard,
    models.CompletionWorkItem,
    models.DocumentApproval,
    models.Invoice,
    models.InvoiceLine,
    models.Payment,
    models.GeneratedDocument,
    models.ServiceAttachment,
    models.Notification,
    models.NotificationDelivery,
    models.ReminderPolicy,
    models.ReminderOccurrence,
    models.CustomerApprover,
    models.JobAssignment,
    models.InternalPurchaseReport,
    models.InternalPurchaseReportLine,
    models.Quotation,
    models.QuotationLine,
    models.EmailApprovalSubmission,
    models.RentalItem,
    models.RentalOrder,
    models.RentalOrderLine,
    models.PendingServiceCharge,
    models.QuoteEmailRequest,
    models.AMCMonthlySummary,
]:
    admin.site.register(model, ADMIN_CLASSES.get(model, ScopedAdmin))

class DocumentTemplateForm(forms.ModelForm):
    class Meta:
        model = models.DocumentTemplate
        fields = "__all__"
        help_texts = {
            "fixed_content": 'Enter a JSON object, for example {"header": "Al Ethijahath"}. '
            "Leave it blank to use no fixed content.",
        }

    def clean_fixed_content(self):
        if self["fixed_content"].data in (None, ""):
            return {}
        content = self.cleaned_data["fixed_content"]
        if not isinstance(content, dict):
            raise ValidationError("Fixed content must be a JSON object, such as {}.")
        return content


@admin.register(models.DocumentTemplate)
class DocumentTemplateAdmin(ScopedAdmin):
    form = DocumentTemplateForm


admin.site.unregister(Group)
admin.site.register(Group, GroupAdmin)


# Audit records should be view-only in admin.
@admin.register(models.AuditEvent)
class AuditEventAdmin(ScopedAdmin):
    list_display = (
        "occurred_at",
        "actor",
        "action",
        "model_label",
        "record_id",
        "source",
    )
    list_filter = ("source", "model_label")
    search_fields = ("action", "record_id")
    readonly_fields = (
        "actor",
        "action",
        "model_label",
        "record_id",
        "occurred_at",
        "changes",
        "reason",
        "source",
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class CustomerCompanyForm(forms.ModelForm):
    account_status = forms.ChoiceField(
        choices=User.Status.choices,
        label='Account status',
        help_text='Set to Active and save to approve this customer. They will be emailed.',
    )

    class Meta:
        model = CustomerCompany
        fields = '__all__'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields['account_status'].initial = (
                self.instance.account_holder.account_status
            )
        else:
            self.fields['account_status'].initial = User.Status.PENDING_APPROVAL


admin.site.unregister(CustomerCompany)


@admin.register(CustomerCompany)
class CustomerCompanyAdmin(ScopedAdmin):
    def get_readonly_fields(self, request, obj=None):
        return [
            *super().get_readonly_fields(request, obj),
            *(
                ["account_holder", "region"]
                if obj and obj.region_id
                else ["account_holder"] if obj else []
            ),
        ]

    form = CustomerCompanyForm
    list_display = ('name', 'contact_name', 'contact_email', 'contact_phone', 'regions', 'status', 'created_at')
    list_filter = ("account_holder__account_status", "region", "is_active")
    search_fields = ('name', 'contact_name', 'contact_email', 'account_holder__email')
    ordering = ('-created_at',)
    list_select_related = ('account_holder',)

    @admin.display(description='Account status', ordering='account_holder__account_status')
    def status(self, obj):
        return obj.account_holder.get_account_status_display()

    @admin.display(description='Region')
    def regions(self, obj):
        return obj.region.name if obj.region_id else "Needs regional review"

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related('sites__region')

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        new_status = form.cleaned_data['account_status']
        user = obj.account_holder
        if user.account_status == new_status:
            return

        user.account_status = new_status
        user.is_active = new_status == User.Status.ACTIVE
        user.save(update_fields=['account_status', 'is_active'])

        if new_status == User.Status.ACTIVE:
            subject = 'Your Al Ethijahath account is approved'
            body = (
                f'Hello {user.get_full_name() or user.email},\n\n'
                'Your company account has been approved. You can now sign in '
                'to the Al Ethijahath client portal with your email and password.\n\n'
                'Al Ethijahath'
            )
        elif new_status == User.Status.REJECTED:
            subject = 'Your Al Ethijahath account request'
            body = (
                f'Hello {user.get_full_name() or user.email},\n\n'
                'We could not approve your account request. Please contact '
                'our support team for details.\n\nAl Ethijahath'
            )
        else:
            return
        transaction.on_commit(
            lambda: send_mail(
                subject,
                body,
                settings.DEFAULT_FROM_EMAIL,
                [user.email],
                fail_silently=True,
            )
        )


@admin.register(models.CreditNote)
class CreditNoteAdmin(ScopedAdmin):
    list_display = ("record_label", "amount", "issued_at", "created_by")
    fields = ("invoice", "number", "amount", "reason")
    search_fields = ("number", "invoice__number", "invoice__company__name")

    def get_queryset(self, request):
        rows = super().get_queryset(request).select_related("invoice", "created_by")
        employee = getattr(request.user, "employee", None)
        if request.user.is_superuser or (employee and employee.global_scope):
            return rows
        return rows.filter(invoice__region_id=employee.region_id) if employee else rows.none()

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "invoice":
            rows = models.Invoice.objects.filter(status="issued")
            employee = getattr(request.user, "employee", None)
            if not request.user.is_superuser and not (employee and employee.global_scope):
                rows = rows.filter(region_id=employee.region_id) if employee else rows.none()
            kwargs["queryset"] = rows
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        obj.created_by = request.user
        super().save_model(request, obj, form, change)


if settings.STAFF_UNFOLD_ENABLED:
    admin.site.index_template = "admin/staff_dashboard.html"
    admin.site.login_template = "admin/staff_login.html"
