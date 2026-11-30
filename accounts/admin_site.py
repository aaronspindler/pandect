from allauth.account.decorators import secure_admin_login
from django.contrib.admin import AdminSite
from django.contrib.auth.decorators import login_not_required
from django.shortcuts import redirect
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache

from .verification import has_verified_email


class PandectAdminSite(AdminSite):
    site_header = "Pandect administration"
    site_title = "Pandect administration"
    index_title = "Manage this installation"
    index_template = "request_activity/admin_index.html"

    def has_permission(self, request):
        return super().has_permission(request) and has_verified_email(request.user)

    @login_not_required
    @method_decorator(never_cache)
    @method_decorator(secure_admin_login)
    def login(self, request, extra_context=None):
        if not self.has_permission(request):
            return redirect("account_email")
        return super().login(request, extra_context=extra_context)
