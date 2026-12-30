from django.contrib import admin
from django.contrib.admin.utils import unquote
from django.contrib.auth import get_user_model
from django.db import transaction
from django.forms.models import BaseInlineFormSet
from django.http import Http404
from django.urls import reverse
from django.utils.crypto import constant_time_compare, salted_hmac

from core.evidence.types import KINDS

from .admin_access import CaseAdminCascadeMixin, CaseScopedReadOnlyAdmin
from .deletion import case_deletion_review
from .models import Case, CaseActivity, CaseInvitation, CaseMembership
from .permissions import accessible_cases, get_case


class CaseMembershipFormSet(BaseInlineFormSet):
    def add_fields(self, form, index):
        super().add_fields(form, index)
        # Django scopes inline instances to the parent; scope submitted IDs too.
        form.fields[self.model._meta.pk.name].queryset = self.get_queryset()

    def save_existing(self, form, obj, commit=True):
        member = super().save_existing(form, obj, commit=commit)
        if commit and "user" in form.changed_data:
            # Reusing an inline row must not transfer an offer or revive consent.
            self.instance.digest_subscriptions.filter(membership=member).delete()
        return member


class CaseMembershipInline(admin.StackedInline):
    model = CaseMembership
    formset = CaseMembershipFormSet
    fields = ("user", "role")
    extra = 1

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "user":
            kwargs["queryset"] = get_user_model().objects.filter(
                is_historical_actor=False
            )
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def has_view_permission(self, request, obj=None):
        return super().has_view_permission(request, obj) and (
            obj is None or obj.owner_id == request.user.pk
        )

    def has_add_permission(self, request, obj=None):
        return super().has_add_permission(request, obj) and (
            obj is None or obj.owner_id == request.user.pk
        )

    def has_change_permission(self, request, obj=None):
        return super().has_change_permission(request, obj) and (
            obj is None or obj.owner_id == request.user.pk
        )

    def has_delete_permission(self, request, obj=None):
        return super().has_delete_permission(request, obj) and (
            obj is None or obj.owner_id == request.user.pk
        )


@admin.register(Case)
class CaseAdmin(CaseAdminCascadeMixin, admin.ModelAdmin):
    list_display = ("__str__", "owner", "created_at")
    list_select_related = ("owner",)
    search_fields = ("name", "=id")
    ordering = ("-created_at", "-pk")
    readonly_fields = ("owner", "created_at")
    inlines = (CaseMembershipInline,)
    actions = None

    def lookup_allowed(self, lookup, value, request):
        return False

    def get_inlines(self, request, obj=None):
        if obj is not None and obj.owner_id == request.user.pk:
            return super().get_inlines(request, obj)
        return ()

    def get_queryset(self, request):
        return (
            super().get_queryset(request).filter(pk__in=accessible_cases(request.user))
        )

    def has_view_permission(self, request, obj=None):
        return super().has_view_permission(request, obj) and (
            obj is None
            or obj.owner_id == request.user.pk
            or obj.memberships.filter(user=request.user).exists()
        )

    def has_change_permission(self, request, obj=None):
        return super().has_change_permission(request, obj) and (
            obj is None or obj.owner_id == request.user.pk
        )

    def has_delete_permission(self, request, obj=None):
        return super().has_delete_permission(request, obj) and (
            obj is None or obj.owner_id == request.user.pk
        )

    def get_fieldsets(self, request, obj=None):
        if obj is None:
            return (
                (
                    None,
                    {
                        "fields": (),
                        "description": (
                            "Save to create a case owned by you. "
                            "You can add collaborators after saving."
                        ),
                    },
                ),
            )
        return ((None, {"fields": self.readonly_fields}),)

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        if request.method == "POST" and object_id is not None:
            with transaction.atomic():
                try:
                    get_case(request.user, unquote(object_id), owner=True, lock=True)
                except Http404:
                    return self._get_obj_does_not_exist_redirect(
                        request, self.opts, object_id
                    )
                return super().changeform_view(
                    request, object_id, form_url, extra_context
                )
        return super().changeform_view(request, object_id, form_url, extra_context)

    def save_model(self, request, obj, form, change):
        if change:
            # Existing case details are read-only. Only the inlines are saved,
            # so a stale admin instance cannot overwrite newer case settings.
            return
        from core.case_search.lifecycle import case_setting_changed

        obj.owner = request.user
        super().save_model(request, obj, form, change)
        case_setting_changed(obj)

    @transaction.atomic
    def delete_view(self, request, object_id, extra_context=None):
        # Lock before Django loads the object it will display or delete. A
        # concurrent rename must not leave the old name on a fresh review.
        try:
            get_case(request.user, unquote(object_id), owner=True, lock=True)
        except Http404:
            return self._get_obj_does_not_exist_redirect(request, self.opts, object_id)
        return super().delete_view(request, object_id, extra_context)

    def _bounded_case_review(self, collector, case, request):
        review = super()._bounded_case_review(collector, case, request)
        # Admin shows per-model counts beyond the ordinary owner summary.
        # Bind those rows too, including replacements with the same counts.
        inventory = sorted(
            (model._meta.label_lower, str(record.pk))
            for model, records in collector.model_objs.items()
            for record in records
        )
        _, revision = case_deletion_review(case)
        request.case_deletion_revision = salted_hmac(
            "cases.admin.deletion", (revision, inventory), algorithm="sha256"
        ).hexdigest()
        return review

    def get_deleted_objects(self, objs, request):
        deleted, counts, permissions, protected = super().get_deleted_objects(
            objs, request
        )
        # Evidence denies individual deletion. An owner may still confirm the
        # entire case cascade, with the ordinary per-model delete permissions.
        for model in KINDS.values():
            opts = model._meta
            if request.user.has_perm(f"{opts.app_label}.delete_{opts.model_name}"):
                permissions.discard(opts.verbose_name)
        if (
            request.method == "POST"
            and not permissions
            and not protected
            and not constant_time_compare(
                request.POST.get("revision", ""), request.case_deletion_revision
            )
        ):
            request.stale_case_review = True
            protected = ["Review the current case before deleting it."]
        return deleted, counts, permissions, protected


@admin.register(CaseActivity)
class CaseActivityAdmin(CaseScopedReadOnlyAdmin):
    list_display = ("case", "work", "evidence", "findings", "important")
    search_fields = ("=id", "=case__id", "case__name")
    fields = (
        "id",
        "case",
        "work",
        "evidence",
        "images",
        "findings",
        "people",
        "vehicles",
        "important",
    )


@admin.register(CaseInvitation)
class CaseInvitationAdmin(CaseScopedReadOnlyAdmin):
    case_owner_only = True
    list_display = ("email", "case", "role", "status", "created_at", "expires_at")
    list_filter = ("role", "delivery_failed")
    search_fields = ("email", "=id", "=case__id", "case__name")
    fields = (
        "id",
        "case",
        "email",
        "role",
        "status",
        "invited_by",
        "created_at",
        "expires_at",
        "last_sent_at",
        "delivery_failed",
        "accepted_at",
        "accepted_by",
        "revoked_at",
    )

    def view_on_site(self, obj):
        return reverse("cases:case_settings", args=[obj.case_id])
