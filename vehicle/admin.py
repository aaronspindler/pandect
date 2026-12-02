from django.contrib import admin

from cases.admin_access import CaseScopedAdmin
from vehicle.models import Vehicle


@admin.register(Vehicle)
class VehicleAdmin(CaseScopedAdmin):
    list_display = ("__str__", "case", "license_plate", "vin", "updated_at")
    list_select_related = ("case",)
    search_fields = ("make", "model", "license_plate", "vin")
    readonly_fields = ("created_at", "updated_at", "notes")
    fieldsets = (
        (
            None,
            {
                "fields": (
                    "case",
                    "make",
                    "model",
                    "year",
                    "color",
                    "license_plate",
                    "vin",
                ),
                "description": ("Enter at least a make, model, license plate, or VIN."),
            },
        ),
        (
            "Record dates",
            {"fields": ("created_at", "updated_at"), "classes": ("collapse",)},
        ),
    )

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
