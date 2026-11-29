from django.contrib import admin
from django.urls import reverse
from django.utils.html import format_html

from cases.admin_access import CaseScopedReadOnlyAdmin
from socialmedia.models import SocialAccount


@admin.register(SocialAccount)
class SocialAccountAdmin(CaseScopedReadOnlyAdmin):
    case_lookup = "person__case"
    fields = (
        "person",
        "platform",
        "username",
        "source",
        "created_at",
        "updated_at",
        "person_accounts",
    )
    list_display = ("username", "platform", "person", "updated_at")
    search_fields = ("username", "platform", "person__first_name", "person__last_name")

    @admin.display(description="Case workspace")
    def person_accounts(self, obj):
        url = reverse(
            "people:detail",
            args=(obj.person.case_id, obj.person_id),
            fragment="social-accounts",
        )
        return format_html('<a href="{}">Open person’s social accounts</a>', url)
