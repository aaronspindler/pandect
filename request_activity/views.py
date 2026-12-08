"""Private installation-wide request history for Django superusers."""

import os
from datetime import UTC, date, datetime, time, timedelta
from sqlite3 import Error as SQLiteError
from uuid import UUID

from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.http import FileResponse, Http404, HttpResponseNotAllowed
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.utils import timezone
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables

from .bodies import open_body
from .spool import heartbeat_is_stale, read_health
from .store import (
    Reader,
    StoreUnavailable,
    delete_event,
    normalize_fingerprint,
    normalize_ip,
)

PAGE_SIZE = 50
GAP_PAGE_SIZE = 20


def can_view_request_activity(user):
    return user.is_active and user.is_staff and user.is_superuser


class RequestSearchForm(forms.Form):
    account = forms.CharField(
        label="Pandect account",
        max_length=150,
        required=False,
        help_text="Enter a username or the account UUID.",
    )
    ip = forms.CharField(label="Client IP address", max_length=45, required=False)
    fingerprint = forms.CharField(
        label="Versioned fingerprint",
        max_length=75,
        required=False,
        help_text="Paste the complete value, including its version prefix.",
    )
    start = forms.DateField(
        label="From date (UTC)",
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    end = forms.DateField(
        label="Through date (UTC)",
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    cursor = forms.CharField(required=False, max_length=75, widget=forms.HiddenInput)
    gap_cursor = forms.DateTimeField(required=False, widget=forms.HiddenInput)

    def clean_account(self):
        value = self.cleaned_data["account"]
        if not value:
            return None
        try:
            return UUID(value)
        except ValueError:
            account = (
                get_user_model()
                .objects.filter(username=value)
                .values_list("pk", flat=True)
                .first()
            )
            if account is None:
                raise forms.ValidationError(
                    "Enter an existing username or an account UUID."
                ) from None
            return account

    def clean_ip(self):
        value = self.cleaned_data["ip"]
        if value:
            try:
                return normalize_ip(value)
            except ValueError as error:
                raise forms.ValidationError(
                    "Enter a valid IPv4 or IPv6 address."
                ) from error
        return None

    def clean_fingerprint(self):
        value = self.cleaned_data["fingerprint"]
        if value:
            try:
                return normalize_fingerprint(value)
            except ValueError as error:
                raise forms.ValidationError(
                    "Enter a complete versioned fingerprint."
                ) from error
        return None

    def clean_cursor(self):
        value = self.cleaned_data["cursor"]
        if value:
            try:
                timestamp, event_id = value.split("|", maxsplit=1)
                occurred_at = datetime.fromisoformat(timestamp)
                if occurred_at.tzinfo is None:
                    raise ValueError
                return occurred_at.astimezone(UTC), UUID(event_id)
            except (OverflowError, ValueError) as error:
                raise forms.ValidationError(
                    "Start a new search to reset the page."
                ) from error
        return None

    def clean(self):
        data = super().clean()
        start = data.get("start")
        end = data.get("end")
        if end == date.max:
            self.add_error("end", "Enter a date before 31 December 9999.")
        elif start and end and end < start:
            self.add_error("end", "Enter a date on or after the start date.")
        return data


def _capture_health():
    path = os.environ.get("PANDECT_REQUEST_ACTIVITY_SPOOL")
    if not path:
        return None
    try:
        state = read_health(path)
    except OSError, SQLiteError, ValueError:
        return None
    if state is not None:
        state["stale"] = heartbeat_is_stale(state["heartbeat_at"], now=timezone.now())
    return state


def _midnight(day):
    return datetime.combine(day, time.min, UTC) if day else None


@sensitive_variables("context", "filters", "page")
def _query_activity(context, filters):
    after = _midnight(filters.get("start"))
    before = (
        _midnight(filters["end"] + timedelta(days=1)) if filters.get("end") else None
    )
    try:
        with Reader() as reader:
            page = reader.lookup(
                account_id=filters.get("account"),
                ip=filters.get("ip"),
                fingerprint=filters.get("fingerprint"),
                after=after,
                before=before,
                cursor=filters.get("cursor"),
                limit=PAGE_SIZE,
            )
            context["page"] = page
            if page.next_cursor is not None:
                occurred_at, event_id = page.next_cursor
                context["next_cursor"] = f"{occurred_at.isoformat()}|{event_id}"
            context["filters"] = {
                key: str(value)
                for key, value in filters.items()
                if key not in {"cursor", "gap_cursor"} and value is not None
            }
            gap_before = filters.get("gap_cursor")
            gaps = reader.gaps(
                after=after,
                before=min(before, gap_before)
                if before and gap_before
                else before or gap_before,
                limit=GAP_PAGE_SIZE + 1,
            )
            context["gaps"] = gaps[:GAP_PAGE_SIZE]
            if len(gaps) > GAP_PAGE_SIZE:
                context["next_gap_cursor"] = gaps[
                    GAP_PAGE_SIZE - 1
                ].started_at.isoformat()
    except StoreUnavailable:
        context["store_unavailable"] = True


@sensitive_post_parameters()
@sensitive_variables("context", "form")
def request_activity(request):
    if not can_view_request_activity(request.user):
        raise PermissionDenied
    if request.method not in {"GET", "HEAD", "POST"}:
        return HttpResponseNotAllowed(("GET", "HEAD", "POST"))

    form = RequestSearchForm(request.POST if request.method == "POST" else None)
    context = {
        **admin.site.each_context(request),
        "title": "Request activity",
        "search_form": form,
        "capture_enabled": settings.PANDECT_REQUEST_ACTIVITY_ENABLED,
    }
    response_status = 200
    if not form.is_bound or form.is_valid():
        context["capture"] = _capture_health()
        _query_activity(context, form.cleaned_data if form.is_bound else {})
        if context.get("store_unavailable"):
            if not context["capture_enabled"] and not os.environ.get(
                "PANDECT_REQUEST_ACTIVITY_READER_DSN"
            ):
                context["unconfigured"] = True
            else:
                response_status = 503
    else:
        response_status = 400
    return TemplateResponse(
        request, "request_activity/admin_activity.html", context, status=response_status
    )


@sensitive_post_parameters()
@sensitive_variables("record", "context", "details")
def request_detail(request, event_id, action="detail"):
    if not can_view_request_activity(request.user):
        raise PermissionDenied
    methods = ("GET", "HEAD", "POST") if action == "delete" else ("GET", "HEAD")
    if request.method not in methods:
        return HttpResponseNotAllowed(methods)
    context = {**admin.site.each_context(request), "title": "Request details"}
    try:
        with Reader() as reader:
            record = reader.get(event_id)
        if record is None:
            raise Http404
        details = record.details
        body = details.get("body", {})
        downloadable = (
            body.get("state") in {"complete", "partial"}
            and body.get("captured_bytes", 0) > 0
        )
        if action == "body":
            if not downloadable:
                raise Http404
            try:
                handle = open_body(event_id, expected_size=body["captured_bytes"])
            except OSError:
                raise StoreUnavailable("Retained body unavailable.") from None
            response = FileResponse(
                handle,
                as_attachment=True,
                filename=f"request-{event_id}.bin",
                content_type="application/octet-stream",
            )
            response.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
            response.headers["X-Content-Type-Options"] = "nosniff"
            return response
        if action == "delete" and request.method == "POST":
            if request.POST.get("confirm") != str(event_id):
                context["confirmation_error"] = True
            else:
                if not delete_event(event_id):
                    raise Http404
                messages.success(request, "Request record deleted.")
                return redirect("request_activity")
        context.update(
            record=record,
            details=details,
            downloadable=downloadable,
            confirm_delete=action == "delete",
        )
        return TemplateResponse(
            request,
            "request_activity/admin_detail.html",
            context,
            status=400 if context.get("confirmation_error") else 200,
        )
    except StoreUnavailable:
        context["store_unavailable"] = True
        return TemplateResponse(
            request, "request_activity/admin_detail.html", context, status=503
        )
