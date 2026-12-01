from allauth.account.admin import EmailAddressAdmin, EmailConfirmationAdmin
from allauth.account.models import EmailAddress, EmailConfirmation
from django.contrib import admin
from django.contrib.admin.utils import NestedObjects
from django.contrib.auth.admin import GroupAdmin, UserAdmin
from django.contrib.auth.models import Group
from django.db import router
from django.utils.translation import gettext_lazy as _

from cases.admin_access import AdminCascadeMixin
from cases.deletion import inaccessible_case_records
from cases.permissions import accessible_cases

from .models import User


class SuperuserIdentityChanges:
    """Global identity mutations can grant access to any account."""

    def has_add_permission(self, request):
        return request.user.is_superuser and super().has_add_permission(request)

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser and super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser and super().has_delete_permission(request, obj)


@admin.register(User)
class PandectUserAdmin(SuperuserIdentityChanges, AdminCascadeMixin, UserAdmin):
    def get_queryset(self, request):
        return super().get_queryset(request).filter(is_historical_actor=False)

    def lookup_allowed(self, lookup, value, request):
        if lookup.split("__", 1)[0] == "password":
            return False
        return super().lookup_allowed(lookup, value, request)

    def get_fieldsets(self, request, obj=None):
        fieldsets = super().get_fieldsets(request, obj)
        if obj is not None and not self.has_change_permission(request, obj):
            # Django renders model values directly in its read-only fieldsets.
            return ((None, {"fields": ("username",)}), *fieldsets[1:])
        return fieldsets

    def get_deleted_objects(self, objs, request):
        collector = NestedObjects(using=router.db_for_write(self.model), origin=objs)
        collector.collect(objs)
        if inaccessible_case_records(
            collector.protected, accessible_cases(request.user), collector.using
        ):
            return (
                [],
                {},
                set(),
                [_("This account is required by retained case records.")],
            )
        _objects, _counts, perms_needed, protected = super().get_deleted_objects(
            objs, request
        )
        accounts = [str(obj) for obj in objs]
        return (
            accounts,
            {self.opts.verbose_name_plural: len(accounts)},
            perms_needed,
            protected,
        )

    fieldsets = (
        (None, {"fields": ("username", "password")}),
        (_("Personal info"), {"fields": ("first_name", "last_name", "email")}),
        (
            _("Access"),
            {"fields": ("is_active", "is_staff", "is_superuser")},
        ),
        (
            _("Advanced permissions"),
            {"fields": ("groups", "user_permissions"), "classes": ("collapse",)},
        ),
        (
            _("Important dates"),
            {"fields": ("last_login", "date_joined"), "classes": ("collapse",)},
        ),
    )


class PandectGroupAdmin(SuperuserIdentityChanges, GroupAdmin):
    pass


class PandectEmailAddressAdmin(SuperuserIdentityChanges, EmailAddressAdmin):
    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "user":
            kwargs["queryset"] = User.objects.filter(is_historical_actor=False)
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    @admin.action(
        permissions=["change"],
        description=EmailAddressAdmin.make_verified.short_description,
    )
    def make_verified(self, request, queryset):
        return super().make_verified(request, queryset)


class PandectEmailConfirmationAdmin(SuperuserIdentityChanges, EmailConfirmationAdmin):
    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser and super().has_view_permission(request, obj)


def restrict_identity_administration(site):
    # Django and allauth register their default model admins during discovery.
    for model, model_admin in (
        (Group, PandectGroupAdmin),
        (EmailAddress, PandectEmailAddressAdmin),
        (EmailConfirmation, PandectEmailConfirmationAdmin),
    ):
        if site.is_registered(model):
            site.unregister(model)
            site.register(model, model_admin)
