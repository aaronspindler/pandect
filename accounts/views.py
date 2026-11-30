from allauth.account.views import EmailView
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from .context_processors import account_case_return
from .forms import TimezoneForm


class AccountEmailView(EmailView):
    def get_success_url(self):
        destination = super().get_success_url()
        return_to = account_case_return(self.request)
        if return_to and destination == reverse("account_email"):
            return reverse("account_email", query={"return_to": return_to})
        return destination


@login_required
@require_http_methods(["GET", "POST"])
def timezone_settings(request):
    form = TimezoneForm(
        request.POST if request.method == "POST" else None, instance=request.user
    )
    if request.method == "POST" and form.is_valid():
        user = form.save(commit=False)
        user.save(update_fields=["timezone"])
        messages.success(request, "Timezone saved.")
        return_to = account_case_return(request)
        return redirect(
            reverse(
                "account_timezone",
                query={"return_to": return_to} if return_to else None,
            )
        )
    return render(request, "accounts/timezone.html", {"form": form})
