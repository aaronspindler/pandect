from django.contrib import admin

from cases.admin_access import CaseRecordAdmin
from vehicle.models import Vehicle


@admin.register(Vehicle)
class VehicleAdmin(CaseRecordAdmin):
    list_display = ("__str__", "case", "license_plate", "vin", "updated_at")
    list_select_related = ("case",)
    search_fields = ("make", "model", "license_plate", "vin")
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
