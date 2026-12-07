"""Open a saved analysis run and handle its lifecycle and estimate actions."""

from urllib.parse import parse_qsl, urlencode
from uuid import uuid4

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.http import Http404, HttpResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.http import (
    require_POST,
    require_safe,
)

from cases.permissions import case_context, case_role, get_case
from config.access import product_login_required
from core.analysis.address_estimates import (
    require_current_geocode_reviews,
    set_address_estimate,
)
from core.analysis.errors import AnalysisError, error_message
from core.analysis.execution import (
    execution_destination,
    requires_inference,
)
from core.analysis.navigation import (
    evidence_return_url,
    finding_url,
    findings_list_query,
    history_query,
    processing_back_query,
    query_suffix,
    result_navigation,
    retained_finding_url,
    run_url,
)
from core.analysis.operations import OPERATIONS, TRANSCRIPTION_COMPARISON
from core.analysis.presentation import measurement_formatter
from core.analysis.result_reader import retained_result_context
from core.analysis.retries import acknowledge_failure, retry_analysis, retry_route
from core.analysis.services import cancel_run, case_run
from core.analysis.source_resolution import resolve_active_inputs
from core.analysis.transcription_compare_views import (
    add_word_playback,
    comparison_result_context,
)
from core.important.navigation import return_params
from core.models import AnalysisResult, AnalysisRun
from geo.analysis import presentation as geo_presentation
from geo.map_tiles import map_tile_context
from people.models import Person
from text.analysis.attributed_sources import (
    restore_excluded_source_links,
    result_batches,
    source_batches,
    verify_saved_membership,
    writing_scope,
)
from text.analysis.contact_reader import contact_search_report
from text.analysis.full_writing_reader import WRITERS_PER_PAGE, full_writing_report
from text.analysis.full_writing_search import OPERATION as FULL_WRITING_SEARCH
from text.analysis.profile_reader import attributed_example_sources, writing_profile
from ui.live import render_live
from ui.navigation import list_query


@product_login_required
@require_safe
def detail(request, case_id, run_id):
    case = get_case(request.user, case_id)
    run = case_run(case, run_id)
    source_error = None
    source_review_changed = False
    source_page = result = None
    writing_sources = []
    profile_sources = None
    full_report = ranked_targets = None
    try:
        if writing := writing_scope(run.operation, run.parameters):
            source_page = Paginator(run.inputs, 50).get_page(
                request.GET.get("source_page")
            )
            writing_sources = [
                source
                for batch in source_batches(
                    case, writing, source_page.object_list, with_content=False
                )
                for source in batch
            ]
            result = AnalysisResult.objects.filter(
                case=case, run=run, run__case=case
            ).first()
            sources = writing_sources
            if result is not None:
                verify_saved_membership(case, writing, run.inputs, result.pk)
                data = result.data
                restore_excluded_source_links(case, writing, run.inputs, data)
                sources = [
                    source
                    for batch in result_batches(
                        case, writing, run.inputs, data, with_content=False
                    )
                    for source in batch
                ]
                if run.operation == "style_profiles":
                    profile_sources = attributed_example_sources(
                        case, writing, run.inputs, data
                    )
                if run.operation == FULL_WRITING_SEARCH:
                    full_report = full_writing_report(
                        case, run, writing, data["full_writing_search"], request.GET
                    )
                if run.operation == "pair_authorship":
                    from text.analysis.ranked_pair import ranked_pair_sources

                    ranked_targets = ranked_pair_sources(case, writing, run.inputs)
        else:
            sources = resolve_active_inputs(run, case, require_current_review=False)
            try:
                require_current_geocode_reviews(run, sources)
            except AnalysisError as error:
                if error.code != "geocode_review_required":
                    raise
                source_review_changed = True
    except (AnalysisError, Http404) as error:
        source_error = error
        sources = []
        writing_sources = []
    if (
        source_error is None
        and run.operation == "sighting_group"
        and run.status == AnalysisRun.Status.COMPLETE
    ):
        if request.headers.get("X-Pandect-Live") == "1":
            return render_live(
                request, "core/analysis/sighting_ready.html", {"case": case, "run": run}
            )
        return redirect(
            retained_finding_url(case.pk, run, 0, history=return_params(request.GET))
        )
    history = history_query(request.GET)
    history_back = processing_back_query(history, batch_id=run.batch_id)
    back_to_batch = "batch" in history_back
    if not back_to_batch:
        history.pop("batch", None)
    reader_url = evidence_return_url(case.pk, request.GET)
    if (
        source_error is None
        and run.operation == "imessage_import"
        and not reader_url
        and request.GET.get("processing") != "1"
    ):
        return redirect(
            reverse("phone:imessage_review", args=[case.pk, run.pk], query=history)
        )
    if (
        source_error is None
        and run.operation == "screenshot_messages"
        and not reader_url
        and request.GET.get("processing") != "1"
        and case_role(case, request.user) in ("owner", "editor")
    ):
        return redirect("phone:screenshot_review", case.pk, run.pk)
    findings_back = findings_list_query(request.GET)
    if findings_back is not None:
        history["return_findings"] = urlencode(findings_back)
    if (
        run.operation in {"imessage_import", "screenshot_messages"}
        and request.GET.get("processing") == "1"
    ):
        history["processing"] = "1"
    if reader_url:
        history["return_evidence"] = request.GET["return_evidence"]
        if back_to_batch:
            history_back["return_evidence"] = history["return_evidence"]
    finding_history = history | return_params(request.GET)
    back_to_analysis = (
        reverse("core:analysis:processing", args=[case.pk])
        + query_suffix(history_back)
        + ("#processing-history" if history_back else "")
    )
    back_label = "Back to batch checks" if back_to_batch else "Back to Processing"
    section = "processing"
    if reader_url and not back_to_batch:
        back_label = "Back to evidence"
        back_to_analysis = reader_url
        section = "evidence"
    elif findings_back is not None and not reader_url:
        back_label = "Back to findings"
        back_to_analysis = reverse(
            "core:analysis:browse", args=[case.pk], query=findings_back
        )
        section = "analysis"
    context = case_context(case, request.user) | {
        "nav_section": section,
        "run": run,
        "history_suffix": query_suffix(finding_history),
        "back_to_analysis": back_to_analysis,
        "back_label": back_label,
        "operation_label": (
            OPERATIONS[run.operation].label
            if run.operation in OPERATIONS
            else "Retained analysis"
        ),
        "retry_submission_id": uuid4(),
        "error_message": error_message(run.error_code),
        "processing": _processing_details(run),
        "source_unavailable": source_error is not None,
        "source_archived": isinstance(source_error, AnalysisError)
        and source_error.code == "source_archived",
        "source_review_changed": source_review_changed,
        "sources": sources,
        "writing_source_page": source_page,
        "writing_sources": writing_sources,
    }
    if writing and run.operation == "pair_authorship" and source_error is None:
        context["ranked_scope"] = writing
        context["ranked_writer"] = Person.objects.filter(
            case=case, pk=writing["candidate_id"]
        ).first()
        context["back_label"] = "Back to writer ranking"
        context["back_to_analysis"] = reverse(
            "core:analysis:detail",
            args=[case.pk, writing["ranking_run_id"]],
            query={
                "writer_page": (writing["ranking_position"] - 1) // WRITERS_PER_PAGE + 1
            },
            fragment=f"writer-{writing['candidate_id']}",
        )
    if run.operation in {"style_profiles", "style_change"} and (
        scope := run.parameters.get("writing_scope")
    ):
        context["writing_scope"] = scope
        if person := Person.objects.filter(case=case, pk=scope["person_id"]).first():
            context["writing_person"] = person
            writing_query = dict(parse_qsl(list_query(request)))
            if run.operation == "style_change":
                writing_query["mode"] = "compare"
            context["writing_url"] = reverse(
                "people:writing_style",
                args=[case.pk, person.pk],
                query=writing_query,
            )
    if run.operation in {"contact_writing_search", FULL_WRITING_SEARCH} and writing:
        context["writing_scope"] = writing
        context["writing_contact"] = Person.objects.filter(
            case=case, pk=writing["contact_id"]
        ).first()
        if writing.get("peer_id"):
            pair = sorted((writing["contact_id"], writing["peer_id"]))
            context["contact_conversation_url"] = reverse(
                "phone:conversation_detail", args=[case.pk, *pair]
            )
            context["contact_search_url"] = reverse(
                "phone:conversation_writing_search",
                args=[case.pk, *pair],
                query={"sender": writing["contact_id"], "from_run": run.pk},
            )
        elif writing["contact_id"] and not writing.get("passage_ids"):
            context["contact_search_url"] = reverse(
                "people:contact_writing_search",
                args=[case.pk, writing["contact_id"]],
                query={"from_run": run.pk},
            )
        else:
            context["contact_search_url"] = reverse(
                "people:case_writing_search", args=[case.pk], query={"from_run": run.pk}
            )
    evidence_keys = {(source.kind, source.item.pk) for source in sources}
    if source_page is not None and source_page.paginator.count != 1:
        evidence_keys.clear()
    if len(evidence_keys) == 1:
        kind, evidence_id = next(iter(evidence_keys))
        context["evidence_analysis_url"] = (
            reverse("core:evidence:detail", args=[case.pk, kind, evidence_id])
            + "#evidence-findings-heading"
        )
    assumptions = {
        key: value
        for key, value in run.parameters.items()
        if not key.startswith("_")
        and not context.get("source_unavailable")
        and run.operation != "journey_claims"
        and not (source_page is not None and key == "writing_scope")
        and not (run.operation == TRANSCRIPTION_COMPARISON and key == "targets")
    }
    context["assumptions"] = measurement_formatter(
        assumptions, case=case, sources=sources, query=request.GET
    )(assumptions)
    if source_error is None:
        if writing is None:
            result = AnalysisResult.objects.filter(
                case=case, run=run, run__case=case
            ).first()
        if result is not None:
            context.update(
                retained_result_context(
                    request,
                    case,
                    run,
                    sources,
                    result=result,
                    history=history,
                    finding_history=finding_history,
                )
            )
            if run.operation == "pair_authorship" and "pair_comparison" in result.data:
                from text.analysis.pair_report import case_report

                context["pair_report"] = case_report(
                    result.data["pair_comparison"],
                    sources,
                    request.get_full_path(),
                    targets=ranked_targets,
                    case_id=case.pk,
                )
            if run.operation == "transcription":
                add_word_playback(
                    case,
                    run,
                    sources,
                    context.get("items", []),
                    result.data.get("items", []),
                )
                if (
                    sources
                    and context["can_edit"]
                    and run.status in {"complete", "partial", "empty"}
                ):
                    context["transcription_comparison_url"] = reverse(
                        "core:analysis:transcription_compare", args=[case.pk, run.pk]
                    )
            elif run.operation == TRANSCRIPTION_COMPARISON:
                context["transcription_comparison"] = comparison_result_context(
                    case, run, sources, result.data
                )
            if run.operation == "contact_writing_search" and result.data.get(
                "contact_search"
            ):
                context["contact_search"] = contact_search_report(
                    case,
                    run.inputs,
                    result.data["contact_search"],
                    request.GET,
                    scope=writing,
                )
            if full_report is not None:
                report = result.data["full_writing_search"]
                context["full_writing"] = full_report
                used = set(report["reference_source_ids"]) | set(
                    report["sample_source_ids"]
                )
                visible = {row["id"] for row in source_page}
                copy_reasons = {
                    key: group["reason"]
                    for group in report.get("copy_groups", [])
                    for key in (group["reference_ids"] or group["sample_ids"])
                    if key in visible
                }
                context["full_writing_inventory"] = [
                    {
                        "source": source,
                        "role": row["writing_role"],
                        "used": source.id in used,
                        "copy_reason": copy_reasons.get(source.id),
                        "exclusions": report.get("text_exclusions", {}).get(
                            source.id, []
                        ),
                    }
                    for source, row in zip(
                        writing_sources, source_page.object_list, strict=True
                    )
                ]
            if (
                run.operation == "style_profiles"
                and run.status
                in {AnalysisRun.Status.COMPLETE, AnalysisRun.Status.INSUFFICIENT}
                and not context["focused_finding"]
            ):
                context["writing_profile"] = writing_profile(
                    case,
                    run,
                    result.data,
                    sources if profile_sources is None else profile_sources,
                    finding_history,
                )
                if writing and context.get("writing_person") and context["can_edit"]:
                    context["writing_compare_url"] = reverse(
                        "people:writing_style",
                        args=[case.pk, context["writing_person"].pk],
                        query=writing_query | {"mode": "compare"},
                    )
    if (
        run.operation in {"style_profiles", "style_change"}
        and writing
        and (selected := context.get("data", {}).get("metrics"))
    ):
        context["writing_coverage"] = {
            "selected": selected["sources_selected"],
            "usable": selected["sources_usable"],
            "omitted": selected["sources_selected"] - selected["sources_usable"],
        }
    if (
        not context["source_unavailable"]
        and run.operation in geo_presentation.PRIMARY_FIELDS
        and (
            context.get("position_map_available") or run.status in ("queued", "running")
        )
    ):
        context["load_observation_map"] = True
        context.update(map_tile_context(request, case))
    finished = run.status in {
        "failed",
        "cancelled",
        "partial",
        "unsupported",
        "insufficient",
        "empty",
        "complete",
    }
    context["can_retry"] = (
        run.operation in OPERATIONS
        and run.operation != TRANSCRIPTION_COMPARISON
        and finished
    )
    if (
        run.operation == TRANSCRIPTION_COMPARISON
        and run.previous_run_id
        and finished
        and source_error is None
        and context["can_edit"]
    ):
        context["transcription_comparison_url"] = reverse(
            "core:analysis:transcription_compare", args=[case.pk, run.previous_run_id]
        )
    if (
        context["can_edit"]
        and context["can_retry"]
        and run.operation == "message_leads"
        and run.error_code == "source_archived"
    ):
        from phone.message_lead_jobs import active_message_lead_focus

        context["retry_current_messages"] = active_message_lead_focus(
            case, run
        ).exists()
    if context["source_archived"] and not context.get("retry_current_messages"):
        context["can_retry"] = False
    elif context["can_edit"] and context["can_retry"]:
        try:
            retry_route(case, run)
        except AnalysisError:
            context["can_retry"] = False
            context["retry_blocked"] = "The service for this run is unavailable."
    return render_live(request, "core/analysis/detail.html", context)


@product_login_required
@require_POST
def cancel(request, case_id, run_id):
    run = cancel_run(request.user, case_id, run_id)
    messages.success(
        request,
        (
            "Processing cancelled. Already dispatched external requests cannot be "
            "recalled; their results will not be published."
        ),
    )
    return redirect(
        run_url(run.case_id, run.pk)
        + query_suffix(result_navigation(request.GET, case_id))
    )


@product_login_required
@require_POST
def acknowledge(request, case_id, run_id):
    run = acknowledge_failure(request.user, case_id, run_id)
    messages.success(
        request, "Failure acknowledged. The missing coverage remains recorded."
    )
    return redirect(
        run_url(case_id, run.pk) + query_suffix(result_navigation(request.GET, case_id))
    )


@product_login_required
@require_POST
def retry(request, case_id, run_id):
    run, created, issue = retry_analysis(
        request.user, case_id, run_id, submission_id=request.POST.get("submission_id")
    )
    if issue:
        reason = (
            "The inputs changed or are no longer available. Start a new analysis "
            "and review its source selection."
        )
        if issue == "prior_run_active":
            reason = (
                "Cancel the earlier run before starting another attempt. Confirm a "
                "stopped worker before recovering abandoned work."
            )
        elif issue in {
            "original_route_unavailable",
            "source_archived",
            "transcription_review_required",
        }:
            reason = error_message(issue)
        messages.error(request, reason)
    elif created:
        messages.success(
            request, "A new run is queued; the earlier history is retained."
        )
    return redirect(
        run_url(run.case_id, run.pk)
        + query_suffix(result_navigation(request.GET, case_id))
    )


@product_login_required
@require_POST
def select_estimate(request, case_id, run_id, item_index):
    action = request.POST.get("action")
    if action not in {"use", "stop"}:
        return HttpResponse("Choose whether to use this estimate.", status=400)
    try:
        set_address_estimate(
            request.user, case_id, run_id, item_index, use=action == "use"
        )
    except AnalysisError, ValidationError:
        messages.error(
            request,
            "The sources changed or are unavailable. The estimate was not updated.",
        )
    else:
        messages.success(
            request,
            "Address estimate selected."
            if action == "use"
            else "Address estimate cleared.",
        )
    return redirect(
        finding_url(
            case_id, run_id, item_index, history=result_navigation(request.GET, case_id)
        )
    )


def _processing_details(run):
    execution = run.parameters.get("_execution", {})
    if not isinstance(execution, dict):
        execution = {}
    if execution:
        label = (
            "External processing"
            if execution.get("location") == "external"
            else "Local processing"
        )
    else:
        label = (
            "External processing approved"
            if run.external_processing
            else "Local processing"
        )
    return {
        "label": label,
        "legacy": not execution
        and bool(
            run.external_processing or requires_inference(run.operation, run.parameters)
        ),
        "model": execution.get("model", ""),
        "runtime": execution.get("runtime", ""),
        "destination": execution_destination(execution)
        if execution.get("location") == "external" and "backend" in execution
        else "",
    }
