"""Shared admin permissions for records belonging to one case."""

from django.contrib import admin
from django.contrib.admin.utils import NestedObjects
from django.db import router
from django.db.models import BinaryField, JSONField, Q, TextField
from django.http import Http404

from .deletion import (
    CASCADE_CONFLICT,
    CASE_DELETION_WEB_ROWS,
    BoundedCaseCollector,
    CaseDeletionTooLarge,
    cascade_conflicts,
    delete_case_record,
    retained_import_blocker,
)
from .models import Case, CaseMembership
from .permissions import accessible_cases, get_case


class AdminCascadeMixin:
    def get_deleted_objects(self, objs, request):
        # Preserve existing parent cascades when a dependent record gains a
        # read-only admin. The flag only lives during Django's collection step.
        request._pandect_admin_collecting_cascade = True
        try:
            return super().get_deleted_objects(objs, request)
        finally:
            del request._pandect_admin_collecting_cascade


class BoundedNestedObjects(BoundedCaseCollector, NestedObjects):
    def related_objects(self, related_model, related_fields, objs):
        rows = super().related_objects(related_model, related_fields, objs)
        deferred = self._large_fields(related_model)
        for relation in related_fields:
            deferred.extend(
                f"{relation.name}__{name}"
                for name in self._large_fields(relation.related_model)
            )
        return rows.defer(*deferred)

    @staticmethod
    def _large_fields(model):
        return [
            field.attname
            for field in model._meta.concrete_fields
            if isinstance(field, (BinaryField, JSONField, TextField))
        ]


class CaseAdminCascadeMixin(AdminCascadeMixin):
    def get_deleted_objects(self, objs, request):
        obj = objs[0]
        case_id = obj.pk if isinstance(obj, Case) else obj.case_id
        # CaseAdmin locks the case before Django loads the confirmation object.
        if request.method == "POST" and not isinstance(obj, Case):
            get_case(request.user, case_id, owner=True, lock=True)
        if blocker := retained_import_blocker(obj):
            return [], {}, set(), [blocker]
        if isinstance(obj, Case):
            collector = BoundedNestedObjects(
                using=router.db_for_write(type(obj)),
                origin=objs,
                row_limit=CASE_DELETION_WEB_ROWS,
            )
        else:
            collector = NestedObjects(using=router.db_for_write(type(obj)), origin=objs)
        try:
            collector.collect(objs)
        except CaseDeletionTooLarge:
            return (
                [],
                {},
                set(),
                ["Delete this large case from its Pandect case settings."],
            )
        if cascade_conflicts(collector, case_id, protected=collector.protected):
            return [], {}, set(), [CASCADE_CONFLICT]
        if isinstance(obj, Case):
            return self._bounded_case_review(collector, obj, request)
        return super().get_deleted_objects(objs, request)

    def _bounded_case_review(self, collector, case, request):
        counts = {
            model._meta.verbose_name_plural: len(records)
            for model, records in collector.model_objs.items()
        }
        request._pandect_admin_collecting_cascade = True
        try:
            permissions = {
                model._meta.verbose_name
                for model, records in collector.model_objs.items()
                if self.admin_site.is_registered(model)
                and any(
                    not self.admin_site.get_model_admin(model).has_delete_permission(
                        request, record
                    )
                    for record in records
                )
            }
        finally:
            del request._pandect_admin_collecting_cascade
        return [str(case)], counts, permissions, list(collector.protected)

    def delete_model(self, request, obj):
        case_id = obj.pk if isinstance(obj, Case) else obj.case_id
        limit = CASE_DELETION_WEB_ROWS if isinstance(obj, Case) else None
        delete_case_record(obj, case_id, row_limit=limit)


class CaseScopedAdmin(CaseAdminCascadeMixin, admin.ModelAdmin):
    actions = None

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related("case")
            .filter(case__in=accessible_cases(request.user))
        )

    def get_editable_cases(self, request):
        return Case.objects.filter(
            Q(owner=request.user)
            | Q(
                memberships__user=request.user,
                memberships__role=CaseMembership.Role.EDITOR,
            ),
            deletion_requested_at__isnull=True,
        ).distinct()

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "case":
            kwargs["queryset"] = self.get_editable_cases(request)
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        return (*fields, "case") if obj is not None else fields

    def save_model(self, request, obj, form, change):
        case = get_case(request.user, obj.case_id, edit=True, lock=True)
        if (
            change
            and not self.model._base_manager.filter(pk=obj.pk, case_id=case.pk).exists()
        ):
            raise Http404("Record no longer available.")
        super().save_model(request, obj, form, change)

    def has_view_permission(self, request, obj=None):
        return super().has_view_permission(request, obj) and (
            obj is None
            or obj.case.owner_id == request.user.pk
            or obj.case.memberships.filter(user=request.user).exists()
        )

    def has_add_permission(self, request):
        return (
            super().has_add_permission(request)
            and self.get_editable_cases(request).exists()
        )

    def has_change_permission(self, request, obj=None):
        return super().has_change_permission(request, obj) and (
            obj is None
            or obj.case.owner_id == request.user.pk
            or obj.case.memberships.filter(
                user=request.user, role=CaseMembership.Role.EDITOR
            ).exists()
        )

    def has_delete_permission(self, request, obj=None):
        return super().has_delete_permission(request, obj) and (
            obj is None or obj.case.owner_id == request.user.pk
        )


class CaseRecordAdmin(CaseScopedAdmin):
    """People and vehicles retain existing notes and skip unchanged saves."""

    readonly_fields = ("created_at", "updated_at", "notes")

    def save_model(self, request, obj, form, change):
        if not change or form.has_changed():
            super().save_model(request, obj, form, change)

    def get_fieldsets(self, request, obj=None):
        fieldsets = super().get_fieldsets(request, obj)
        if obj is not None and obj.notes:
            return (
                *fieldsets,
                ("Saved notes", {"fields": ("notes",), "classes": ("collapse",)}),
            )
        return fieldsets


class CaseScopedReadOnlyAdmin(admin.ModelAdmin):
    """Inspect explicit fields without exposing workflow-managed mutations."""

    case_lookup = "case"
    case_owner_only = False
    actions = None
    fields = ("id",)
    list_display = ("id",)
    search_fields = ("=id",)
    show_full_result_count = False
    view_on_site = False

    def get_queryset(self, request):
        cases = accessible_cases(request.user)
        if self.case_owner_only:
            cases = cases.filter(owner=request.user)
        return (
            super()
            .get_queryset(request)
            .select_related(self.case_lookup)
            .filter(**{f"{self.case_lookup}__in": cases})
        )

    def get_readonly_fields(self, request, obj=None):
        return self.fields

    def lookup_allowed(self, lookup, value, request):
        # Django also accepts arbitrary local field lookups by default. Hidden
        # payloads and credentials must not be queryable through the list URL.
        field, _, operator = lookup.partition("__")
        return field in self.get_list_filter(request) and operator in (
            "",
            "exact",
            "isnull",
            "gte",
            "lt",
        )

    def has_view_permission(self, request, obj=None):
        return super().has_view_permission(request, obj) and (
            obj is None or self.get_queryset(request).filter(pk=obj.pk).exists()
        )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return obj is not None and getattr(
            request, "_pandect_admin_collecting_cascade", False
        )
