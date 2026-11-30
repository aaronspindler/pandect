from django.contrib.admin.apps import AdminConfig


class PandectAdminConfig(AdminConfig):
    default_site = "accounts.admin_site.PandectAdminSite"

    def ready(self):
        super().ready()

        from django.contrib import admin

        from .admin import restrict_identity_administration

        restrict_identity_administration(admin.site)
