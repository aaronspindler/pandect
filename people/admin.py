from django.contrib import admin

from cases.admin_access import CaseRecordAdmin
from people.models import Person


@admin.register(Person)
class PersonAdmin(CaseRecordAdmin):
    list_display = ("__str__", "case", "email", "phone_number", "updated_at")
    list_select_related = ("case",)
    search_fields = ("first_name", "last_name", "email", "phone_number")
    fieldsets = (
        (
            None,
            {
                "fields": (
                    "case",
                    "first_name",
                    "last_name",
                    "phone_number",
                    "email",
                    "address",
                ),
                "description": (
                    "Enter at least a first name, last name, phone number, or email."
                ),
            },
        ),
        (
            "Record dates",
            {"fields": ("created_at", "updated_at"), "classes": ("collapse",)},
        ),
    )
