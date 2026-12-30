"""Choose exact retained sources and request analysis."""

from dataclasses import dataclass
from urllib.parse import urlencode

from django.contrib import messages
from django.core.exceptions import NON_FIELD_ERRORS, ValidationError
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from audio.navigation import audio_reader_params
from cases.permissions import case_context, get_case
from config.access import product_login_required
from core.analysis.errors import AnalysisError, error_message
from core.analysis.findings import additional_operations
from core.analysis.forms import analysis_form
from core.analysis.manual import selected_analysis_variants, start_selected_analysis
from core.analysis.navigation import query_suffix, run_url
from core.analysis.operations import (
    CASE_OPERATIONS,
    INPUT_GUIDANCE,
    OPERATION_GROUPS,
    OPERATIONS,
)
from core.analysis.readiness import (
    COORDINATE_OPERATIONS,
    TEXT_OPERATIONS,
    ConfigurationBlocker,
    configuration_readiness,
    source_readiness,
)
from core.analysis.source_picker import CALL_RECORDING_OPERATIONS, EXTRACTIONS_BY_KIND
from core.analysis.sources import selection
from core.case_search.discovery import literal_query, related_sources
from core.evidence.navigation import collection_return_params
from core.evidence.queries import get_evidence
from core.evidence.types import CALL_KINDS, KIND_LABELS
from document.analysis import references


def operation_groups(case, operations, params, *, base_url=""):
    """Use the same routes as the submission form without loading source records."""
    ready = []
    unavailable = {}
    for group, choices in OPERATION_GROUPS.items():
        available = []
        for key, description in choices.items():
            if key not in operations:
                continue
            choice = {
                "key": key,
                "label": operations[key].label,
                "description": description,
                "url": base_url + query_suffix({"operation": key} | params),
            }
            if next(selected_analysis_variants(case, key, {}), None) is not None:
                available.append(choice)
            else:
                reason = (
                    configuration_readiness(key, case=case)
                    or ConfigurationBlocker.MISSING_SERVICE
                )
                unavailable.setdefault(reason, []).append(choice)
        if available:
            ready.append((group, available))
    return {"operation_groups": ready, "unavailable_groups": list(unavailable.items())}


def _selected_evidence(case, kind, evidence_id, focused_source):
    if evidence_id is not None:
        item = get_evidence(case, kind, evidence_id)
    elif focused_source:
        try:
            if (
                len(focused_source) > 500
                or not 2 <= len(focused_source.split(":")) <= 5
            ):
                raise ValueError
            focused = selection(focused_source)
            item = get_evidence(case, focused["kind"], focused["id"])
        except ValueError, IndexError, ValidationError:
            raise Http404("Source not found.") from None
        kind = focused["kind"]
    else:
        return None
    if item.is_archived:
        raise Http404("Restore this evidence before analyzing it.")
    return kind, item


@dataclass(frozen=True)
class _Origin:
    """The evidence behind a direct action or a preselected case source."""

    evidence: tuple | None
    direct: bool
    focused_source: str
    all_sources: bool
    kind: str

    def operations(self):
        available = (
            additional_operations(*self.evidence) if self.direct else CASE_OPERATIONS
        )
        if not self.kind:
            return available
        return {
            name: spec for name, spec in available.items() if self.kind in spec.kinds
        }


def _origin(request, case, kind, evidence_id):
    focused_source = request.GET.get("source", "")
    evidence = _selected_evidence(case, kind, evidence_id, focused_source)
    kind_filter = evidence[0] if evidence else request.GET.get("type", "")
    return _Origin(
        evidence=evidence,
        direct=evidence_id is not None,
        focused_source=focused_source,
        all_sources=evidence_id is None
        and bool(focused_source)
        and request.GET.get("all_sources") == "1",
        kind=kind_filter if kind_filter in KIND_LABELS else "",
    )


def _chooser_navigation(request, case, origin):
    evidence = origin.evidence
    evidence_url = ""
    reader_params = collection_return_params(request.GET)
    collection_origin = reader_params is not None
    reader_params = reader_params or {}
    if evidence:
        if origin.kind == "audio" or origin.kind in CALL_KINDS:
            reader_params.update(audio_reader_params(request.GET))
        evidence_url = reverse(
            "core:evidence:detail",
            args=[case.pk, evidence[0], evidence[1].pk],
            query=reader_params,
        )
    elif collection_origin:
        evidence_url = reverse(
            "core:evidence:list", args=[case.pk], query=reader_params
        )
    chooser_params = {"source": origin.focused_source} if origin.focused_source else {}
    if origin.all_sources:
        chooser_params["all_sources"] = "1"
    if origin.kind and not evidence:
        chooser_params["type"] = origin.kind
    if collection_origin:
        chooser_params["return_collection"] = urlencode(reader_params)
    result_query = {}
    if evidence:
        result_query["return_evidence"] = urlencode(
            {"kind": evidence[0], "evidence": evidence[1].pk, "reader": "1"}
            | reader_params
        )
    elif collection_origin:
        result_query["return_evidence"] = urlencode({"reader": "list"} | reader_params)
    chooser_context = case_context(case, request.user) | {
        "nav_section": "analysis",
        "evidence": evidence[1] if evidence else None,
        "evidence_url": evidence_url,
        "collection_query": chooser_params.get("return_collection"),
        "evidence_collection_suffix": query_suffix(reader_params),
        "chooser_url": request.path + query_suffix(chooser_params),
        "chooser_kinds": KIND_LABELS.items(),
        "chooser_kind": origin.kind,
    }
    return chooser_context, chooser_params, result_query


def _assignment_options(operation):
    # A source has one assignment. Translate each row back into the existing
    # source and group fields so full-page and partial requests validate alike.
    if operation == "exhibit_inventory":
        return {
            "report": "PDF report",
            "inventory": "IPED inventory",
            "reference": "Reference file for one row",
            "auto": "File to compare",
        }
    if operation in {"style_change", "pair_authorship"}:
        return {
            "group_a": "First writing sample",
            "group_b": "Second writing sample",
        }
    if operation in {"sessions", "session_summaries", "comm_patterns"}:
        return {
            "auto": "Use inferred grouping",
            "break_before": "Start a session here",
            "join_before": "Continue the previous session",
        }
    return {}


def _posted_selection(request, assignments):
    if request.method != "POST":
        return None, None
    posted = request.POST.copy()
    browse = posted.get("browse_sources")
    if assignments:
        for name, assignment in request.POST.items():
            if name.startswith("assign:") and (
                assignment in assignments or assignment == "unassigned"
            ):
                token = name.removeprefix("assign:")
                posted.appendlist("sources", token)
                if assignment not in {"auto", "unassigned"}:
                    posted.appendlist(assignment, token)
    if posted.get("remove_source"):
        posted.setlist(
            "sources",
            [
                value
                for value in posted.getlist("sources")
                if value != posted["remove_source"]
            ],
        )
        browse = "remove"
    if browse == "clear":
        posted["q"] = ""
    return posted, browse


def _source_navigation(navigation, browse):
    try:
        sources_page = max(1, int(navigation.get("sources_page", "1")))
    except ValueError:
        sources_page = 1
    sources_cursor = navigation.get("sources_cursor", "")
    sources_reverse = navigation.get("sources_reverse") == "1"
    if browse in {"search", "clear"}:
        sources_page, sources_cursor, sources_reverse = 1, "", False
    elif browse in {"next", "previous"}:
        sources_reverse = browse == "previous"
        sources_cursor = navigation.get(
            "source_before" if sources_reverse else "source_after", ""
        )
        sources_page = max(1, sources_page + (-1 if sources_reverse else 1))
    return {
        "sources_page": sources_page,
        "sources_cursor": sources_cursor,
        "sources_reverse": sources_reverse,
    }


def _needs_retained_choice(case, operation, origin, call_recording):
    source = origin.focused_source
    if origin.all_sources or source.count(":") != 1:
        return False
    if call_recording or operation == "source_dependence" and origin.kind in CALL_KINDS:
        return True
    if origin.kind not in EXTRACTIONS_BY_KIND or (
        operation not in TEXT_OPERATIONS and operation not in COORDINATE_OPERATIONS
    ):
        return False
    return source_readiness(case, operation, [(source, "")])[source]["blocking"]


def _source_form(posted, browse, choose_retained, exact_source, **options):
    # Paging and filtering carry an unfinished draft. Only submissions should
    # bind the form and run validation, even if a template asks for errors.
    data = None if browse else posted
    if browse:
        options["selected_sources"] = posted.getlist("sources")
    reset_source_page = False
    try:
        form = analysis_form(data, **options)
    except Http404:
        if not options["sources_cursor"]:
            raise
        options.update(sources_page=1, sources_cursor="", sources_reverse=False)
        form = analysis_form(data, **options)
        reset_source_page = True
    if browse:
        for name, field in form.fields.items():
            form.initial[name] = field.widget.value_from_datadict(posted, {}, name)
    elif posted is None and choose_retained:
        form.initial.pop("sources", None)
    elif posted is None and exact_source:
        if exact_source not in dict(form.fields["sources"].choices):
            raise Http404("Source not available for this analysis.")
        form.initial["sources"] = [exact_source]
    return form, reset_source_page


def _source_picker(request, case, operation, origin, chooser_params, assignments):
    call_recording = (
        origin.kind in CALL_KINDS and operation in CALL_RECORDING_OPERATIONS
    )
    choose_retained = _needs_retained_choice(case, operation, origin, call_recording)
    fixed = (
        origin.direct
        or (choose_retained and operation != "document_comparison")
        or (call_recording and origin.evidence is not None and not origin.all_sources)
        or (
            operation == "recording_comparison"
            and origin.focused_source.count(":") == 3
            and not origin.all_sources
        )
    )
    exact_source = (
        "" if choose_retained or origin.all_sources else origin.focused_source
    )
    posted, browse = _posted_selection(request, assignments)
    navigation = posted if posted is not None else request.GET
    allow_search = not fixed and operation != "image_similarity"
    query = literal_query(navigation.get("q", "")) if allow_search else ""
    local_only = (
        operation in references.OPERATIONS or navigation.get("local_only") == "1"
    )
    related = None
    context = {}
    if operation in {
        "source_dependence",
        "email_attachments",
        "bagit_receipt",
        "droid_report",
        "event_notices",
        "travel_history",
    }:
        local_only = True
        context["search_permitted"] = False
    elif browse == "search" and query and not local_only:
        related = related_sources(case, request.user, query)
    form, reset_source_page = _source_form(
        posted,
        browse,
        choose_retained,
        exact_source,
        actor=request.user,
        case=case,
        operation=operation,
        query=query,
        related=related,
        evidence=origin.evidence if fixed else None,
        selected_sources=(exact_source,) if exact_source else (),
        **_source_navigation(navigation, browse),
    )
    source_update = (
        browse in {"search", "clear", "next", "previous", "remove"}
        and request.headers.get("X-Pandect-Analysis-Browse") == "1"
    )
    if reset_source_page and not source_update:
        messages.info(request, "The source list changed. Showing the first page.")
    context |= {
        "form": form,
        "query": query,
        "local_only": local_only,
        "fixed_source": fixed,
        "allow_source_search": allow_search,
        "source_page_reset": reset_source_page and source_update,
        "case_sources_url": reverse(
            "core:analysis:create",
            args=[case.pk],
            query=chooser_params | {"operation": operation, "all_sources": "1"},
        )
        if choose_retained and fixed
        else "",
        "choose_call_recording": choose_retained and call_recording,
    }
    if operation in references.OPERATIONS:
        context["search_permitted"] = False
    return context, source_update


def _submit(request, case, form, chooser_params, result_query, query):
    try:
        selected = form.cleaned_data["sources"]
        if form.cleaned_data["operation"] == "claim_comparison":
            from text.claim_comparison_views import prepare

            return prepare(
                request,
                case,
                selected,
                submission_id=form.cleaned_data["submission_id"],
                chooser_query=chooser_params,
                result_query=result_query,
                picker_state={
                    "q": query,
                    "sources_page": form.source_page.number,
                    "sources_cursor": form.sources_cursor,
                    "sources_reverse": "1" if form.sources_reverse else "",
                },
            )
        batch, runs, created = start_selected_analysis(
            request.user,
            case.pk,
            form.cleaned_data["operation"],
            [selection(value) for value in selected],
            form.parameters(),
            submission_id=form.cleaned_data["submission_id"],
            route_token=request.POST.get("route_token", ""),
        )
    except (ValidationError, AnalysisError) as error:
        form.add_error(
            None,
            error if isinstance(error, ValidationError) else error_message(error.code),
        )
        return None
    messages.success(
        request,
        "Analysis queued." if created else "This analysis was already queued.",
    )
    if len(runs) == 1:
        return redirect(
            run_url(runs[0].case_id, runs[0].pk) + query_suffix(result_query)
        )
    return redirect(
        reverse(
            "core:analysis:processing",
            args=(case.pk,),
            query={"batch": batch.pk} | result_query,
            fragment="processing-history",
        )
    )


def _source_context(form, operation, assignments, *, posted):
    assignments_by_source = {
        token: key
        for key in assignments
        if key in form.fields
        for token in form[key].value() or ()
    }
    source_options = []
    current_sources = dict(form.source_page)
    show_related = bool(form.related_choices)
    for choice in form["sources"]:
        token = str(choice.data["value"])
        if form.search_notice and token in current_sources:
            choice.data["group"] = "Unfiltered sources"
        elif token in form.related_choices or token in current_sources:
            group, match = form.matches.choice_match(token, form.related)
            show_related |= group == "Related sources"
            choice.data.update(group=group, match=match)
        else:
            choice.data["group"] = "Selected on other pages"
        if assignments or token in current_sources or token in form.related_choices:
            if operation == "image_similarity" and token in current_sources:
                choice.data["image_id"] = token.removeprefix("image:")
            if choice.data["selected"]:
                choice.data["assignment"] = assignments_by_source.get(token, "auto")
            source_options.append(
                (choice, token.count(":") == 1, form.readiness.get(token))
            )
    return {
        "has_compatible_source": any(
            not readiness["blocking"] for readiness in form.readiness.values()
        ),
        "assignment_options": assignments.items(),
        "assignment_fields": [form[key] for key in assignments if key in form.fields],
        "has_blocked_selection": bool(form.unavailable_sources)
        or posted
        and any(
            form.readiness.get(value, {}).get("blocking")
            for value in (form["sources"].value() or ())
        ),
        "search_notice": form.search_notice,
        "source_options": source_options,
        "show_related": show_related,
        "operation": operation,
        "operation_label": OPERATIONS[operation].label,
        "input_guidance": INPUT_GUIDANCE.get(operation, ""),
        "result_guidance": next(
            (
                keys[operation]
                for keys in OPERATION_GROUPS.values()
                if operation in keys
            ),
            "",
        ),
    }


@product_login_required
@require_http_methods(["GET", "POST"])
def create(request, case_id, kind=None, evidence_id=None):
    case = get_case(request.user, case_id, edit=True)
    origin = _origin(request, case, kind, evidence_id)
    operations = origin.operations()
    chooser_context, chooser_params, result_query = _chooser_navigation(
        request, case, origin
    )
    operation = (
        request.POST.get("operation")
        if request.method == "POST"
        else request.GET.get("operation")
    )
    if operation not in operations:
        if request.method == "GET" or not operations:
            chooser_context.update(operation_groups(case, operations, chooser_params))
            return render(request, "core/analysis/create.html", chooser_context)
        operation = next(iter(operations))
    if operation == "journey_claims":
        from geo.journey_claim_views import create as create_comparison

        return create_comparison(
            request, case, chooser_query=chooser_params, result_query=result_query
        )
    assignments = _assignment_options(operation)
    picker_context, source_update = _source_picker(
        request, case, operation, origin, chooser_params, assignments
    )
    form = picker_context["form"]
    form.fields["operation"].choices = [
        (key, spec.label) for key, spec in operations.items()
    ]
    if form.is_valid():
        if response := _submit(
            request, case, form, chooser_params, result_query, picker_context["query"]
        ):
            return response
        if form.has_error(NON_FIELD_ERRORS, code="review_transfers"):
            # The policy may have changed while the submission waited for
            # the case lock. Refresh the notice without repeating a search.
            case = get_case(request.user, case_id, edit=True)
            chooser_context.update(case_context(case, request.user))
            form.refresh_processing_notice(case, request.user)
    if operation == "proximity":
        from geo.map_tiles import map_tile_context

        chooser_context.update(map_tile_context(request, case))
    return render(
        request,
        "core/analysis/create.html#source_update"
        if source_update
        else "core/analysis/create.html",
        chooser_context
        | picker_context
        | _source_context(
            form, operation, assignments, posted=request.method == "POST"
        ),
    )
