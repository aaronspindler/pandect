"""Open a saved analysis run and handle its lifecycle and estimate actions."""

from dataclasses import dataclass, field
from urllib.parse import parse_qsl, urlencode
from uuid import uuid4

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Page, Paginator
from django.db import transaction
from django.http import Http404, HttpResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.http import (
    require_POST,
    require_safe,
)

from cases.permissions import (
    case_context,
    case_role,
    get_case,
    get_case_for_verified_user,
)
from config.access import product_login_required
from core.analysis.address_estimates import (
    require_current_geocode_reviews,
    set_address_estimate,
)
from core.analysis.approval import REVIEW_TRANSFERS
from core.analysis.errors import VERIFICATION_STATUS, AnalysisError, error_message
from core.analysis.execution import (
    execution_destination,
    requires_inference,
)
from core.analysis.navigation import (
    evidence_return_label,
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
from core.analysis.passages import changed_passage_response, claim_trace
from core.analysis.presentation import measurement_formatter
from core.analysis.published import earlier_identifier_rules, earlier_plate_warning
from core.analysis.result_reader import ResultReader
from core.analysis.retries import (
    acknowledge_failure,
    retry_analysis,
    retry_notice,
    retry_route,
    retry_scope,
)
from core.analysis.services import cancel_run, case_run
from core.analysis.source_resolution import (
    resolve_active_inputs,
    resolve_review_inputs,
    verified_reference_sources,
    verified_result_sources,
)
from core.analysis.source_reviews import (
    REVIEW_FORMS,
    add_claim_warnings,
    add_reviews,
    current_comparisons,
)
from core.analysis.transcription_compare_views import (
    add_word_playback,
    comparison_result_context,
)
from core.evidence.citation_navigation import citation_navigation_context
from core.important.navigation import return_params
from core.models import AnalysisResult, AnalysisReview, AnalysisRun
from geo.analysis import presentation as geo_presentation
from geo.map_tiles import map_tile_context
from image.comparisons import valid_comparison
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


@dataclass
class _RunInputs:
    """Only expose saved output after checking its exact source inventory."""

    sources: list
    error: AnalysisError | Http404 | None = None
    review_changed: bool = False
    result: AnalysisResult | None = None
    source_page: Page | None = None
    writing_sources: list = field(default_factory=list)
    profile_sources: list | None = None
    full_report: dict | None = None
    ranked_targets: dict | None = None


def _saved_result(case, run):
    return AnalysisResult.objects.filter(case=case, run=run, run__case=case).first()


def _writing_inputs(case, run, writing, source_page, query):
    visible = [
        source
        for batch in source_batches(
            case, writing, source_page.object_list, with_content=False
        )
        for source in batch
    ]
    result = _saved_result(case, run)
    inputs = _RunInputs(
        visible, result=result, source_page=source_page, writing_sources=visible
    )
    if result is None:
        return inputs
    verify_saved_membership(case, writing, run.inputs, result.pk)
    data = result.data
    restore_excluded_source_links(case, writing, run.inputs, data)
    inputs.sources = [
        source
        for batch in result_batches(case, writing, run.inputs, data, with_content=False)
        for source in batch
    ]
    if run.operation == "style_profiles":
        inputs.profile_sources = attributed_example_sources(
            case, writing, run.inputs, data
        )
    if run.operation == FULL_WRITING_SEARCH:
        inputs.full_report = full_writing_report(
            case, run, writing, data["full_writing_search"], query
        )
    if run.operation == "pair_authorship":
        from text.analysis.ranked_pair import ranked_pair_sources

        inputs.ranked_targets = ranked_pair_sources(case, writing, run.inputs)
    return inputs


def _run_inputs(case, run, writing, query):
    source_page = None
    try:
        if writing:
            source_page = Paginator(run.inputs, 50).get_page(query.get("source_page"))
            return _writing_inputs(case, run, writing, source_page, query)
        sources = resolve_review_inputs(run, case)
        try:
            require_current_geocode_reviews(run, sources)
        except AnalysisError as error:
            if error.code != "geocode_review_required":
                raise
            return _RunInputs(sources, review_changed=True)
        return _RunInputs(sources)
    except (AnalysisError, Http404) as error:
        return _RunInputs([], error=error, source_page=source_page)


def _specialized_reader(request, case, run, reader_url, history):
    if run.operation == "sighting_group" and run.status == AnalysisRun.Status.COMPLETE:
        if request.headers.get("X-Pandect-Live") == "1":
            return render_live(
                request, "core/analysis/sighting_ready.html", {"case": case, "run": run}
            )
        return redirect(
            retained_finding_url(case.pk, run, 0, history=return_params(request.GET))
        )
    if reader_url or request.GET.get("processing") == "1":
        return None
    if run.operation == "imessage_import":
        return redirect(
            reverse("phone:imessage_review", args=[case.pk, run.pk], query=history)
        )
    if run.operation == "screenshot_messages" and case_role(case, request.user) in (
        "owner",
        "editor",
    ):
        return redirect("phone:screenshot_review", case.pk, run.pk)
    return None


def _navigation(query, case_id, run, reader_url, history, history_back):
    history = history.copy()
    back_to_batch = "batch" in history_back
    findings_back = findings_list_query(query)
    if findings_back is not None:
        history["return_findings"] = urlencode(findings_back)
    if (
        run.operation in {"imessage_import", "screenshot_messages"}
        and query.get("processing") == "1"
    ):
        history["processing"] = "1"
    if reader_url:
        history["return_evidence"] = query["return_evidence"]
        if back_to_batch:
            history_back = history_back | {
                "return_evidence": history["return_evidence"]
            }
    finding_history = history | return_params(query)
    back_to_analysis = (
        reverse("core:analysis:processing", args=[case_id])
        + query_suffix(history_back)
        + ("#processing-history" if history_back else "")
    )
    back_label = "Back to batch checks" if back_to_batch else "Back to Processing"
    section = "processing"
    if reader_url and not back_to_batch:
        back_label = evidence_return_label(reader_url)
        back_to_analysis = reader_url
        section = "evidence"
    elif findings_back is not None and not reader_url:
        back_label = "Back to findings"
        back_to_analysis = reverse(
            "core:analysis:browse", args=[case_id], query=findings_back
        )
        section = "analysis"
    links = {
        "nav_section": section,
        "back_to_analysis": back_to_analysis,
        "back_label": back_label,
    }
    return links, history, finding_history


def _add_writing_links(request, context, writing):
    case, run = context["case"], context["run"]
    if (
        writing
        and run.operation == "pair_authorship"
        and not context["source_unavailable"]
    ):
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


def _add_source_details(request, context):
    case, run = context["case"], context["run"]
    sources, source_page = context["sources"], context["writing_source_page"]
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


def _writing_inventory(inputs):
    report = inputs.result.data["full_writing_search"]
    used = set(report["reference_source_ids"]) | set(report["sample_source_ids"])
    visible = {row["id"] for row in inputs.source_page}
    copy_reasons = {
        key: group["reason"]
        for group in report.get("copy_groups", [])
        for key in (group["reference_ids"] or group["sample_ids"])
        if key in visible
    }
    return [
        {
            "source": source,
            "role": row["writing_role"],
            "used": source.id in used,
            "copy_reason": copy_reasons.get(source.id),
            "exclusions": report.get("text_exclusions", {}).get(source.id, []),
        }
        for source, row in zip(
            inputs.writing_sources, inputs.source_page.object_list, strict=True
        )
    ]


def _add_result(request, context, inputs, writing, history, finding_history):
    case, run = context["case"], context["run"]
    sources, result = inputs.sources, inputs.result
    context.update(
        ResultReader(
            request,
            case,
            run,
            sources,
            result=result,
            history=history,
            finding_history=finding_history,
        ).context()
    )
    if run.operation in REVIEW_FORMS:
        add_reviews(request, context)
    elif run.operation == "claim_comparison":
        add_claim_warnings(case, result, context["items"])
        if not context["focused_finding"]:
            context["claim_trace"] = claim_trace(
                context["items"], sources, run.parameters
            )
    elif run.operation == "transcription":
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
    _add_writing_result(request, context, inputs, writing, finding_history)


def _add_writing_result(request, context, inputs, writing, finding_history):
    case, run = context["case"], context["run"]
    sources, result = inputs.sources, inputs.result
    if run.operation == "pair_authorship" and "pair_comparison" in result.data:
        from text.analysis.pair_report import case_report

        context["pair_report"] = case_report(
            result.data["pair_comparison"],
            sources,
            request.get_full_path(),
            targets=inputs.ranked_targets,
            case_id=case.pk,
        )
    if run.operation == "contact_writing_search" and result.data.get("contact_search"):
        context["contact_search"] = contact_search_report(
            case,
            run.inputs,
            result.data["contact_search"],
            request.GET,
            scope=writing,
        )
    if inputs.full_report is not None:
        context["full_writing"] = inputs.full_report
        context["full_writing_inventory"] = _writing_inventory(inputs)
    if (
        run.operation == "style_profiles"
        and run.status in {AnalysisRun.Status.COMPLETE, AnalysisRun.Status.INSUFFICIENT}
        and not context["focused_finding"]
    ):
        context["writing_profile"] = writing_profile(
            case,
            run,
            result.data,
            sources if inputs.profile_sources is None else inputs.profile_sources,
            finding_history,
        )
        if writing and context.get("writing_person") and context["can_edit"]:
            context["writing_compare_url"] = reverse(
                "people:writing_style",
                args=[case.pk, context["writing_person"].pk],
                query=dict(parse_qsl(list_query(request))) | {"mode": "compare"},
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


def _add_run_actions(request, context):
    case, run = context["case"], context["run"]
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
        and run.error_code != "order_review_limit"
        and finished
    )
    context["older_identifier_rules"] = earlier_identifier_rules(run)
    context["earlier_plate_warning"] = earlier_plate_warning(run)
    if (
        run.operation == TRANSCRIPTION_COMPARISON
        and run.previous_run_id
        and finished
        and not context["source_unavailable"]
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
            _, route = retry_route(case, run)
        except AnalysisError:
            context["can_retry"] = False
            context["retry_blocked"] = "The service for this run is unavailable."
        else:
            scope = retry_scope(case, run=run, route=route)
            context.update(retry_notice(case, request.user, scope, run_id=run.pk))


@product_login_required
@require_safe
def detail(request, case_id, run_id):
    case = get_case(request.user, case_id)
    run = case_run(case, run_id)
    return _detail(request, case, run)


def _detail(request, case, run, *, review_form=None, status=200):
    writing = writing_scope(run.operation, run.parameters)
    inputs = _run_inputs(case, run, writing, request.GET)
    if run.operation == "image_similarity":
        case = get_case_for_verified_user(request.user.pk, case.pk)
    history = history_query(request.GET)
    history_back = processing_back_query(history, batch_id=run.batch_id)
    if "batch" not in history_back:
        history.pop("batch", None)
    reader_url = evidence_return_url(case.pk, request.GET)
    if inputs.error is None:
        if response := _specialized_reader(request, case, run, reader_url, history):
            return response
        if writing is None:
            inputs.result = _saved_result(case, run)
            if (
                run.operation == "image_similarity"
                and inputs.result
                and not valid_comparison(run, inputs.result)
            ):
                inputs = _RunInputs([], error=AnalysisError("source_unavailable"))
            if inputs.result:
                try:
                    inputs.sources = verified_result_sources(
                        request.user.pk, run, inputs.sources, inputs.result.data
                    )
                    inputs.sources = verified_reference_sources(
                        request.user.pk, run, inputs.sources
                    )
                except AnalysisError as error:
                    inputs = _RunInputs([], error=error)
    code = getattr(inputs.error, "code", "")
    navigation, history, finding_history = _navigation(
        request.GET, case.pk, run, reader_url, history, history_back
    )
    context = (
        case_context(case, request.user)
        | navigation
        | {
            "run": run,
            "history_suffix": query_suffix(finding_history),
            "operation_label": (
                OPERATIONS[run.operation].label
                if run.operation in OPERATIONS
                else "Retained analysis"
            ),
            "retry_submission_id": uuid4(),
            "recheck_submission_id": uuid4(),
            "error_message": error_message(run.error_code),
            "processing": _processing_details(run),
            "source_unavailable": inputs.error is not None,
            "verification_message": error_message(code)
            if code in VERIFICATION_STATUS
            else "",
            "source_archived": isinstance(inputs.error, AnalysisError)
            and inputs.error.code == "source_archived",
            "source_review_changed": inputs.review_changed,
            "sources": inputs.sources,
            "writing_source_page": inputs.source_page,
            "writing_sources": inputs.writing_sources,
        }
    )
    _add_writing_links(request, context, writing)
    _add_source_details(request, context)
    if inputs.result is not None:
        _add_result(request, context, inputs, writing, history, finding_history)
        if run.operation == "identifier_link":
            context["operation_label"] = "Identifier link review"
            reviews = inputs.result.reviews.filter(case=case).select_related(
                "reviewed_by__historical_attribution"
            )
            if context.get("focused_finding"):
                reviews = reviews.filter(item_index=context["items"][0]["index"])
            context["identifier_reviews"] = Paginator(reviews, 25).get_page(
                request.GET.get("reviews")
            )
    else:
        context.update(citation_navigation_context(request))
    _add_run_actions(request, context)
    if review_form is not None:
        context["review_form"] = review_form
    if run.operation == "claim_comparison" and (
        changed := changed_passage_response(request, case)
    ):
        return changed
    response = render_live(
        request,
        "core/analysis/detail.html",
        context,
        status=VERIFICATION_STATUS.get(code, status),
    )
    if response.status_code == 429:
        response["Retry-After"] = "60"
    return response


def _review_target(request, case_id, run_id, index):
    history = result_navigation(request.GET, case_id)
    if citation_navigation_context(request, reader_path=run_url(case_id, run_id)):
        history["source_return"] = request.GET["source_return"]
    page = request.GET.get("difference_page", "")
    if len(page) <= 4 and page.isdecimal() and int(page) > 1:
        history["difference_page"] = int(page)
    return finding_url(case_id, run_id, index, history=history)


@product_login_required
@require_POST
@transaction.atomic
def source_review(request, case_id, run_id):
    case = get_case(request.user, case_id, edit=True, lock=True)
    run = case_run(case, run_id)
    if run.operation not in REVIEW_FORMS:
        raise Http404("Comparison unavailable.")
    try:
        resolve_active_inputs(run, case)
    except AnalysisError:
        return _detail(request, case, run, status=409)
    result = current_comparisons(case, run.operation).filter(run=run).first()
    if not result or (
        run.operation == "image_similarity" and not valid_comparison(run, result)
    ):
        return _detail(request, case, run, status=409)
    try:
        index = int(request.GET.get("finding", "")) - 1
        if not 0 <= index < len(result.data["items"]):
            raise ValueError
    except ValueError:
        raise Http404("Comparison unavailable.") from None
    latest = result.reviews.filter(case=case, item_index=index).first()
    form = REVIEW_FORMS[run.operation](request.POST)
    if request.POST.get("revision", "") != (str(latest.pk) if latest else ""):
        form.add_error(
            None, "Another review was saved. Check it before saving your decision."
        )
        return _detail(request, case, run, review_form=form, status=409)
    if not form.is_valid():
        return _detail(request, case, run, review_form=form, status=400)
    get_case_for_verified_user(request.user.pk, case.pk, edit=True)
    AnalysisReview.objects.create(
        case=case,
        result=result,
        item_index=index,
        reviewed_by=request.user,
        **form.cleaned_data,
    )
    messages.success(request, "Source review saved.")
    return redirect(_review_target(request, case.pk, run.pk, index))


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
        request.user,
        case_id,
        run_id,
        submission_id=request.POST.get("submission_id"),
        route_token=request.POST.get("route_token", ""),
    )
    if issue:
        reason = (
            "The inputs changed or are no longer available. Start a new analysis "
            "and review its source selection."
        )
        if issue == "review_transfers":
            reason = REVIEW_TRANSFERS
        elif issue == "prior_run_active":
            reason = (
                "Cancel the earlier run before starting another attempt. Confirm a "
                "stopped worker before recovering abandoned work."
            )
        elif issue in VERIFICATION_STATUS or issue in {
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
    return redirect(_review_target(request, case_id, run_id, item_index))


def _processing_details(run):
    execution = run.parameters.get("_execution", {})
    if not isinstance(execution, dict):
        execution = {}
    external = (
        execution.get("location") == "external"
        if execution
        else run.external_processing
    )
    return {
        "label": "External processing" if external else "Local processing",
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
