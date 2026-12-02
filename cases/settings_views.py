"""Render Case Settings and handle case details and processing approvals."""

import logging
from functools import partial

from django.contrib import messages
from django.db import transaction
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.http import require_http_methods, require_POST

from config.access import product_login_required
from core.analysis.approval import case_approval_context, scope_description

from . import transfer
from .analysis_settings import change_ai_settings, change_external_approval
from .forms import CaseAISettingsForm, CaseForm, CaseReportingTimezoneForm
from .permissions import get_case
from .responses import render_case

logger = logging.getLogger("pandect.cases")


@product_login_required
@require_http_methods(["GET", "POST"])
def case_settings(request, case_id):
    status = 200
    latest_details = None
    if request.method == "POST":
        with transaction.atomic():
            case = get_case(request.user, case_id, owner=True, lock=True)
            saved_updated_at = case.updated_at.isoformat()
            saved_details = {"name": case.name}
            form = CaseForm(request.POST, instance=case)
            if form.is_valid():
                if form.cleaned_data["expected_updated_at"] != saved_updated_at:
                    latest_details = saved_details
                    form.data = form.data.copy()
                    form.data["expected_updated_at"] = saved_updated_at
                    form.add_error(
                        None,
                        "This case changed while you were editing. Your proposed "
                        "values are preserved below. Review the latest saved "
                        "details, then save your reviewed changes.",
                    )
                    # ModelForm validation mutates its instance; keep case context
                    # on the saved name while bound fields retain the user's draft.
                    case.refresh_from_db()
                    status = 409
                else:
                    form.save()
                    if "name" in form.changed_data:
                        transaction.on_commit(
                            partial(
                                logger.info,
                                "event=case_details_updated target=Case/%s",
                                case.pk,
                            )
                        )
                    messages.success(request, "Case details saved.")
                    return redirect("cases:case_settings", case_id=case.pk)
    else:
        case = get_case(request.user, case_id, owner=True)
        form = CaseForm(instance=case)
    return _render_case_settings(
        request, case, status=status, form=form, latest_details=latest_details
    )


def _render_case_settings(
    request,
    case,
    *,
    status=200,
    form=None,
    latest_details=None,
    ai_settings_form=None,
    reporting_timezone_form=None,
):
    invitations = list(case.invitations.all())
    return render_case(
        request,
        "cases/settings.html",
        case,
        status=status,
        form=form if form is not None else CaseForm(instance=case),
        ai_settings_form=ai_settings_form
        if ai_settings_form is not None
        else CaseAISettingsForm(case=case),
        reporting_timezone_form=reporting_timezone_form
        if reporting_timezone_form is not None
        else CaseReportingTimezoneForm(case=case),
        latest_details=latest_details,
        can_export_case=transfer.enabled(),
        memberships=case.memberships.select_related("user").order_by("user__username"),
        pending_invitations=[item for item in invitations if item.is_pending],
        invitation_history=[item for item in invitations if not item.is_pending],
        external_analysis=case_approval_context(case, request.user),
    )


@product_login_required
@require_POST
def case_reporting_timezone(request, case_id):
    status = 200
    with transaction.atomic():
        case = get_case(request.user, case_id, owner=True, lock=True)
        form = CaseReportingTimezoneForm(request.POST, case=case)
        if form.is_valid():
            if (
                form.cleaned_data["expected_timezone"] != case.reporting_timezone
                or form.cleaned_data["expected_enabled"] != case.daily_reports_enabled
            ):
                form.data = form.data.copy()
                form.data["expected_timezone"] = case.reporting_timezone
                form.data["expected_enabled"] = case.daily_reports_enabled
                saved_zone = case.reporting_timezone or "UTC (default)"
                saved_reports = "on" if case.daily_reports_enabled else "off"
                form.add_error(
                    None,
                    f"The saved reporting timezone is now {saved_zone}. "
                    f"Automatic reports are {saved_reports}. "
                    "Review your choice, then save again.",
                )
                status = 409
            else:
                timezone_name = form.cleaned_data["reporting_timezone"]
                enabled = form.cleaned_data["daily_reports_enabled"]
                if (timezone_name, enabled) != (
                    case.reporting_timezone,
                    case.daily_reports_enabled,
                ):
                    case.reporting_timezone = timezone_name
                    case.daily_reports_enabled = enabled
                    case.save(
                        update_fields=("reporting_timezone", "daily_reports_enabled")
                    )
                    transaction.on_commit(
                        partial(
                            logger.info,
                            "event=case_reporting_updated target=Case/%s "
                            "daily_reports_enabled=%s",
                            case.pk,
                            enabled,
                        )
                    )
                    if enabled and case.external_ai_enabled:
                        from phone.daily_tasks import wake_case_daily_analysis

                        wake_case_daily_analysis(case.pk)
                messages.success(request, "Conversation reporting settings saved.")
                return redirect(
                    reverse(
                        "cases:case_settings",
                        args=(case.pk,),
                        fragment="conversation-reporting",
                    )
                )
    return _render_case_settings(
        request, case, status=status, reporting_timezone_form=form
    )


@product_login_required
@require_POST
def case_ai_settings(request, case_id):
    change = change_ai_settings(request.user, case_id, request.POST)
    case, form, outcome = change.case, change.form, change.outcome
    if outcome in {"invalid", "stale"}:
        return _render_case_settings(
            request,
            case,
            status=409 if outcome == "stale" else 200,
            ai_settings_form=form,
        )
    if outcome == "no_review":
        return redirect(
            reverse(
                "cases:case_settings", args=(case.pk,), fragment="external-analysis"
            )
        )
    if outcome in {"review", "select_destinations"}:
        return render_case(
            request,
            "cases/ai_review.html",
            case,
            destinations=[
                scope_description(scope) | {"scope_id": str(i)}
                for i, scope in enumerate(change.scopes)
            ],
            hosting=form.destinations,
            proposal=[
                (
                    "review_action",
                    request.POST.get("review_action")
                    if request.POST.get("action") == "approve"
                    else request.POST.get("action", "save"),
                )
            ]
            + [
                (name, form.cleaned_data[name])
                for name in form.fields
                if name in form.data
            ],
            review_confirmation=change.confirmation,
            error="Select the destinations you want to approve."
            if outcome == "select_destinations"
            else "",
            selected_scope_ids=change.selected_scope_ids,
        )
    messages.success(request, "AI processing settings saved.")
    return redirect(
        reverse("cases:case_settings", args=(case.pk,), fragment="ai-processing")
    )


@product_login_required
@require_POST
def case_external_analysis(request, case_id):
    outcome = change_external_approval(
        request.user,
        case_id,
        request.POST.get("action"),
        request.POST.get("confirmation", ""),
    )
    if outcome == "stale":
        messages.error(request, "Settings changed. Review the current destinations.")
    elif outcome == "destination_revoked":
        messages.success(request, "Destination approval revoked for this case.")
    elif outcome == "revoked":
        messages.success(request, "External analysis approval revoked for this case.")
    elif outcome == "geographic_approved":
        messages.success(request, "Geographic destinations approved for this case.")
    elif outcome == "tiles_approved":
        messages.success(request, "Background map provider approved for this case.")
    return redirect(
        reverse("cases:case_settings", args=(case_id,), fragment="ai-processing")
    )
