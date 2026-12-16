"""Render Case Settings and handle case details and processing preferences."""

import logging
from functools import partial

from django.conf import settings
from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import Http404
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.crypto import constant_time_compare
from django.views.decorators.http import require_http_methods, require_POST

from config.access import product_login_required
from core.analysis.approval import scope_description
from core.analysis.execution import (
    MAP_TILES,
    configured_external_executions,
    configured_map_tiles,
    execution_confirmation,
    transfer_scope,
)
from core.case_search.cloudflare import configured_destination
from core.case_search.indexing import delete_case_search
from core.models import HostedSearchIndex

from . import transfer
from .analysis_settings import change_ai_settings
from .external import external_services_allowed
from .forms import CaseAISettingsForm, CaseForm, CaseReportingTimezoneForm
from .permissions import get_case
from .responses import render_case

logger = logging.getLogger("pandect.cases")


def _configured_destinations(case):
    executions = configured_external_executions(case=case)
    if tiles := configured_map_tiles():
        executions[MAP_TILES] = tiles
    scopes = []
    for operation, execution in executions.items():
        scope = transfer_scope(operation, execution)
        if scope and scope not in scopes:
            scopes.append(scope)
    return [scope_description(scope) for scope in scopes]


@product_login_required
@require_http_methods(["GET", "POST"])
def delete_search_index(request, case_id):
    case = get_case(request.user, case_id, owner=True)
    index = HostedSearchIndex.objects.filter(
        case_key=case.pk, retired=False, r2_bucket=""
    ).first()
    if not index and request.method == "GET":
        raise Http404("Search index not found.")
    destination = configured_destination()
    allowed = bool(
        index
        and external_services_allowed(case)
        and destination
        and destination["account"] == index.account
    )
    confirmation = (
        execution_confirmation(
            "case.delete_search_index",
            [
                str(case.pk),
                str(request.user.pk),
                str(case.external_ai_revision),
                str(index.pk),
            ],
            [index.account, index.namespace, allowed],
        )
        if index
        else ""
    )
    if request.method == "POST":
        if (
            index
            and constant_time_compare(
                request.POST.get("confirmation", ""), confirmation
            )
            and delete_case_search(
                case,
                request.user,
                index_id=index.pk,
                revision=case.external_ai_revision,
            )
        ):
            logger.info("event=case_search_deletion_requested target=Case/%s", case.pk)
            messages.success(request, "Search index deletion requested.")
            return redirect(
                reverse(
                    "cases:case_settings", args=(case.pk,), fragment="ai-processing"
                )
            )
        return render_case(
            request, "cases/delete_search_index.html", case, status=409, stale=True
        )
    return render_case(
        request,
        "cases/delete_search_index.html",
        case,
        confirmation=confirmation,
        allowed=allowed,
        index=index,
    )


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
    pending = Q(accepted_at__isnull=True, revoked_at__isnull=True)
    indexes = HostedSearchIndex.objects.filter(case_key=case.pk)
    search_destination = configured_destination()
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
        pending_invitations=case.invitations.filter(pending),
        invitation_history=Paginator(case.invitations.exclude(pending), 25).get_page(
            request.GET.get("invitations_page")
        ),
        airgap=settings.PANDECT_AIRGAP,
        remote_media=settings.PANDECT_MEDIA_BACKEND == "r2",
        external_destinations=_configured_destinations(case),
        hosted_search_configured=bool(search_destination),
        hosted_search_namespace=search_destination["namespace"]
        if search_destination
        else "",
        hosted_search_available=bool(search_destination)
        and not case.search_index_deleted,
        has_search_index=indexes.filter(retired=False, r2_bucket="").exists(),
        search_cleanup_pending=indexes.filter(
            retired=True, cleanup_requested=True
        ).exists(),
        legacy_search_retained=indexes.filter(
            Q(retired=True, cleanup_requested=False) | ~Q(r2_bucket="")
        ).exists(),
        evidence_chat_endpoint=settings.PANDECT_CLOUDFLARE_AGENT.get("url"),
    )


@product_login_required
@require_POST
def case_reporting_timezone(request, case_id):
    status = 200
    with transaction.atomic():
        case = get_case(request.user, case_id, owner=True, lock=True)
        form = CaseReportingTimezoneForm(request.POST, case=case)
        if form.is_valid():
            # Pages opened before this preference was added only edit reporting.
            edits_message_leads = "expected_message_leads" in request.POST
            if (
                form.cleaned_data["expected_timezone"] != case.reporting_timezone
                or form.cleaned_data["expected_enabled"] != case.daily_reports_enabled
                or (
                    edits_message_leads
                    and form.cleaned_data["expected_message_leads"]
                    != case.automatic_message_leads_enabled
                )
            ):
                form.data = form.data.copy()
                form.data["expected_timezone"] = case.reporting_timezone
                form.data["expected_enabled"] = case.daily_reports_enabled
                form.data["expected_message_leads"] = (
                    case.automatic_message_leads_enabled
                )
                saved_zone = case.reporting_timezone or "UTC (default)"
                saved_reports = "on" if case.daily_reports_enabled else "off"
                saved_leads = "on" if case.automatic_message_leads_enabled else "off"
                form.add_error(
                    None,
                    f"The saved reporting timezone is now {saved_zone}. "
                    f"Automatic reports are {saved_reports}. "
                    f"Automatic message leads are {saved_leads}. "
                    "Review your choice, then save again.",
                )
                status = 409
            else:
                timezone_name = form.cleaned_data["reporting_timezone"]
                enabled = form.cleaned_data["daily_reports_enabled"]
                automatic_leads = (
                    form.cleaned_data["automatic_message_leads_enabled"]
                    if edits_message_leads
                    else case.automatic_message_leads_enabled
                )
                reporting_changed = (timezone_name, enabled) != (
                    case.reporting_timezone,
                    case.daily_reports_enabled,
                )
                leads_changed = automatic_leads != case.automatic_message_leads_enabled
                if reporting_changed or leads_changed:
                    case.reporting_timezone = timezone_name
                    case.daily_reports_enabled = enabled
                    case.automatic_message_leads_enabled = automatic_leads
                    case.save(
                        update_fields=(
                            "reporting_timezone",
                            "daily_reports_enabled",
                            "automatic_message_leads_enabled",
                        )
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
                    if (
                        reporting_changed
                        and enabled
                        and external_services_allowed(case)
                    ):
                        from phone.daily_tasks import wake_case_daily_analysis

                        wake_case_daily_analysis(case.pk)
                    if leads_changed:
                        from phone.message_lead_jobs import wake_message_lead_scan

                        wake_message_lead_scan(case.pk)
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
    messages.success(request, "External service settings saved.")
    return redirect(
        reverse("cases:case_settings", args=(case.pk,), fragment="ai-processing")
    )
