"""Complete, case-scoped browsing of retained finding projections."""

import re
from itertools import batched
from urllib.parse import urlencode

from django import forms
from django.conf import settings
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import (
    Exists,
    F,
    Func,
    JSONField,
    OuterRef,
    Q,
    TextField,
    Value,
)
from django.db.models.functions import Cast
from django.http import Http404

from core.analysis.address_estimates import address_estimate
from core.analysis.errors import AnalysisError
from core.analysis.execution import requires_inference
from core.analysis.navigation import citation_context_links, retained_finding_url
from core.analysis.operations import OPERATIONS
from core.analysis.presentation import participant_names, participant_text
from core.analysis.projection import finding_values, is_timing_only
from core.analysis.published import (
    SUCCESSFUL,
    archived_result_ids,
    latest_successful_run_id,
)
from core.analysis.ranking import rank_findings
from core.analysis.review_signals import classify_review_signal_v1
from core.case_search.discovery import discover
from core.evidence.queries import person_evidence, scoped_evidence
from core.evidence.types import KIND_LABELS, KINDS
from core.models import (
    AnalysisFinding,
    AnalysisFindingSource,
    AnalysisRun,
)
from people.models import Person

PER_PAGE = 25
VALUE_HEADINGS = {
    "entities",
    "native_text",
    "plate_ocr",
    "transcription",
    "copied_text",
    "content_events",
    "question_synthesis",
}
TIMING_ONLY_FINDINGS = Q(result__run__operation="conversation_link", weak=True)
REPORT_OPERATIONS = (
    "comm_patterns",
    "session_summaries",
    "style_profiles",
    "text_topics",
)
REPORT_DETAIL_LABELS = {
    "conversation_link": (
        "Unresolved reference suggestion",
        "continued_topic",
        "correction",
    ),
    "style_change": (
        "Group A coverage",
        "Group B coverage",
        "Mean message words",
        "Mean sentence words",
        "Possible observed-style change interval",
        "Punctuation per 100 words",
        "Recurring wording comparison",
        "Uppercase letter ratio",
        "Vocabulary ratio",
    ),
    "transcription": (
        "Coarse transcript candidate",
        "Interval without transcribed text",
        "Unresolved recording interval",
    ),
}
ADJACENCY_BASIS = "temporal adjacency; lexical overlap is a separate weak content cue"
RUN_DETAIL_OPERATIONS = (
    "audio_metadata",
    "geocode_locations",
    "image_metadata",
    "native_text",
    "ocr",
    "sessions",
)
RUN_DETAIL_LABELS = {
    "claim_comparison": (
        "Source claim",
        "Same original as claim source",
        "Exact copy of claim source",
    ),
    "entities": ("Date candidate", "Amount candidate"),
    "geographic_context": (
        "Map context excluded",
        "Map context unavailable",
        "Map reference coverage",
    ),
    "location_quality": ("Source-row ordering discrepancy",),
    "movement_routines": (
        "Period A observation coverage",
        "Period B observation coverage",
        "Selected calendar-month coverage",
    ),
    "normalize_addresses": ("Address derivative",),
    "plate_ocr": ("Plate search coverage",),
    "transcription": ("Digital-zero recording interval",),
    "travel_discrepancies": ("Source-row ordering discrepancy",),
}
ROUTINE_MAP_RELATIONS = ("Nearby feature", "Nearby map label; no boundary supplied")
# A feature name may contain line breaks. The retained relation follows the name.
ROUTINE_MAP_RELATION_LINE = (
    r"\nSpatial relation: ("
    + "|".join(map(re.escape, ROUTINE_MAP_RELATIONS))
    + r")(?=\n|$)(?!.*\nSpatial relation: )"
)
OBSERVATION_COVERAGE = (
    "No configured discrepancy found; source accuracy remains unknown.",
    "No usable coordinates; spatial checks unavailable",
)
BLANK_RUN_DETAILS = {
    "claim_comparison": "Unresolved",
    "plate_ocr": "",
}
SINGLETON_RUN_DETAILS = {
    "spatial_groups": (re.compile(r"^Spatial group [0-9]+$"), "Observations"),
    "candidate_visits": (
        re.compile(r"^Place [0-9]+ visit frequency$"),
        "Candidate visits",
    ),
    "movement_routines": (
        re.compile(r"^Place [0-9]+ → place [0-9]+$"),
        "Candidate journeys",
    ),
}


def is_run_detail(operation, item):
    """Recognize saved context that does not belong in Findings."""
    label = item.get("label", "")
    text = item.get("text", "").strip()
    if rule := SINGLETON_RUN_DETAILS.get(operation):
        pattern, measure = rule
        if pattern.fullmatch(label) and item.get("values", {}).get(measure) == 1:
            return True
    return (
        operation in RUN_DETAIL_OPERATIONS
        or label == "Unsupported retained input"
        or label in RUN_DETAIL_LABELS.get(operation, ())
        or operation == "geographic_context"
        and item.get("values", {}).get("Spatial relation") in ROUTINE_MAP_RELATIONS
        or operation == "location_quality"
        and label == "Observation quality"
        and text in OBSERVATION_COVERAGE
        or operation in BLANK_RUN_DETAILS
        and (not BLANK_RUN_DETAILS[operation] or label == BLANK_RUN_DETAILS[operation])
        and not text
        or operation == "plate_ocr"
        and item.get("values", {}).get("Weak plate region") is True
    )


def run_detail_projections():
    """Match known legacy output without loading canonical result payloads."""
    details = (
        Q(result__run__operation__in=RUN_DETAIL_OPERATIONS)
        | Q(label="Unsupported retained input")
        | Q(
            result__run__operation="geographic_context",
            search_text__regex=ROUTINE_MAP_RELATION_LINE,
        )
        | Q(
            result__run__operation="location_quality",
            label="Observation quality",
            preview__in=OBSERVATION_COVERAGE,
        )
        | Q(result__run__operation="plate_ocr", weak=True)
        | Q(
            result__run__operation="claim_comparison",
            label="Unresolved",
            search_text__startswith="Unresolved\n\nText basis: ",
            search_text__contains=(
                "\nReason: No relevant passage was identified in this source."
            ),
        )
        | Q(
            result__run__operation="plate_ocr",
            label__startswith="Possible plate · region ",
            search_text__regex=(
                r"^[^\n]+\n\nRecognition status: No plate-length text recognized\n"
            ),
        )
    )
    for operation, labels in RUN_DETAIL_LABELS.items():
        details |= Q(result__run__operation=operation, label__in=labels)
    for operation, (pattern, measure) in SINGLETON_RUN_DETAILS.items():
        details |= Q(
            result__run__operation=operation,
            label__regex=pattern.pattern,
            search_text__regex=rf"\n{measure}: 1(\n|$)",
        )
    return details


def is_result_detail(operation, item):
    """Keep routine report rows in the saved run."""
    label = item.get("label")
    return (
        operation in REPORT_OPERATIONS
        or item.get("report_only") is True
        or label in REPORT_DETAIL_LABELS.get(operation, ())
        or (
            operation == "conversation_link"
            and label == "Candidate exchange sequence"
            and item.get("values", {}).get("basis") == ADJACENCY_BASIS
            and classify_review_signal_v1(operation, item) != "native_reply"
        )
        or (
            operation == "transcription"
            and label == "Transcript segment candidate"
            and (
                not item.get("text", "").strip()
                or classify_review_signal_v1(operation, item) != "uncertain_speech"
            )
        )
    )


def result_detail_projections():
    # Match known legacy projections without loading canonical result JSON.
    details = (
        Q(result__run__operation__in=REPORT_OPERATIONS)
        | (
            Q(
                result__run__operation="conversation_link",
                label="Candidate exchange sequence",
                weak=False,
                search_text__contains=f"\nbasis: {ADJACENCY_BASIS}",
            )
            & ~Q(review_signal="native_reply")
        )
        | (
            Q(
                result__run__operation="transcription",
                label="Transcript segment candidate",
            )
            & ~Q(review_signal="uncertain_speech")
        )
    )
    for operation, labels in REPORT_DETAIL_LABELS.items():
        details |= Q(result__run__operation=operation, label__in=labels)
    return details


def raw_finding_item(data_field="result__data"):
    """Fetch a single canonical item without loading the rest of the result."""
    return Func(
        F(data_field),
        Value("items"),
        Cast(F("item_index"), TextField()),
        function="jsonb_extract_path",
        output_field=JSONField(),
    )


@transaction.atomic
def project_result(result):
    """Publish a rebuildable projection atomically alongside its canonical result."""
    from core.analysis.report_index import measurements_v1, timing_values_v1
    from core.models import AnalysisReportIndex

    metrics = result.data.get("metrics")
    AnalysisReportIndex.objects.update_or_create(
        result=result,
        defaults={
            "text": measurements_v1(result.run.operation, metrics),
            "timing_values": timing_values_v1(result.run.operation, metrics),
        },
    )
    inputs = {source["id"]: source for source in result.run.inputs}
    operation = result.run.operation
    if operation == "comm_patterns":
        from phone.analysis.saved_timing import INLINE_MEMBERS, timing_members

        if len(inputs) > INLINE_MEMBERS:
            timing_members(result.case, result)
    items = (
        (index, item)
        for index, item in enumerate(result.data.get("items", []))
        if not (is_result_detail(operation, item) or is_timing_only(operation, item))
        # Chronology, conversation groups and estimate provenance use these rows.
        and (
            operation == "sessions"
            or operation == "entities"
            and item.get("label") == "Date candidate"
            or operation == "geocode_locations"
            and address_estimate(item) is not None
            or not is_run_detail(operation, item)
        )
    )
    for chunk in batched(items, 500, strict=False):
        findings = [
            AnalysisFinding(
                case_id=result.case_id,
                result=result,
                item_index=index,
                **finding_values(operation, item, inputs=inputs),
            )
            for index, item in chunk
        ]
        AnalysisFinding.objects.bulk_create(findings, batch_size=500)
        references = (
            AnalysisFindingSource(
                case_id=result.case_id,
                finding=finding,
                source_id=key,
                kind=inputs[key]["kind"],
                evidence_id=inputs[key]["evidence_id"],
                attachment_id=inputs[key].get("attachment_id"),
                source_sha256=inputs[key]["sha256"],
            )
            for finding, (_, item) in zip(findings, chunk, strict=True)
            for key in dict.fromkeys(item.get("source_ids", []))
            if key in inputs
        )
        for source_chunk in batched(references, 500, strict=False):
            AnalysisFindingSource.objects.bulk_create(source_chunk, batch_size=500)


class FindingScopeForm(forms.Form):
    kind = forms.ChoiceField(
        label="Evidence type",
        required=False,
        choices=[("", "All evidence types"), *KIND_LABELS.items()],
    )
    evidence = forms.UUIDField(
        label="Specific evidence", required=False, widget=forms.HiddenInput
    )
    person = forms.ModelChoiceField(
        label="Person",
        queryset=Person.objects.none(),
        required=False,
        empty_label="All people",
    )
    history = forms.ChoiceField(
        label="Result history",
        required=False,
        choices=[
            ("", "Latest results"),
            ("all", "All saved results"),
        ],
    )

    def __init__(self, data, *, case):
        super().__init__(data)
        self.fields["person"].queryset = Person.objects.filter(case=case)


class CatalogueForm(FindingScopeForm):
    q = forms.CharField(label="Search findings", required=False, max_length=200)
    method = forms.ChoiceField(label="Method", required=False)
    sort = forms.ChoiceField(label="Sort by", required=False)
    weak = forms.ChoiceField(
        label="Timing-only findings",
        required=False,
        choices=[("", "Hide"), ("1", "Show")],
        widget=forms.HiddenInput,
    )
    field_order = (
        "q",
        "method",
        "kind",
        "evidence",
        "person",
        "history",
        "sort",
        "weak",
    )

    def __init__(self, data, *, case):
        super().__init__(data, case=case)
        self.fields["sort"].choices = [
            (
                "",
                "Evidence review order"
                if self.data.get("evidence")
                else "Newest first",
            ),
            ("value", "Highest value first"),
        ]
        methods = set(
            AnalysisRun.objects.filter(case=case)
            .exclude(operation__in=OPERATIONS)
            .order_by()
            .values_list("operation", flat=True)
            .distinct()
        )
        methods.update(OPERATIONS.keys() - {*REPORT_OPERATIONS, *RUN_DETAIL_OPERATIONS})
        self.fields["method"].choices = [
            ("", "All methods"),
            *sorted(
                (
                    (key, OPERATIONS[key].label if key in OPERATIONS else key)
                    for key in methods
                ),
                key=lambda choice: choice[1],
            ),
        ]


def finding_queryset(
    case, filters, *, person=None, labels=None, include_run_details=False
):
    """Return filtered items before pagination."""
    queryset = (
        AnalysisFinding.objects.filter(
            case=case,
            result__case=case,
            result__run__case=case,
            result__run__status__in=SUCCESSFUL,
            hidden_from_catalogue=False,
        )
        .filter(
            Q(result__run__previous_run__isnull=True)
            | Q(result__run__previous_run__case=case)
        )
        .exclude(result_detail_projections())
    )
    if not include_run_details:
        queryset = queryset.exclude(run_detail_projections())
    if filters.get("history") != "all":
        queryset = queryset.filter(
            result__run_id=latest_successful_run_id(
                case, "result__run__equivalence_key"
            )
        )
    if filters.get("weak") != "1":
        queryset = queryset.exclude(TIMING_ONLY_FINDINGS)
    if filters.get("q"):
        queryset = queryset.filter(pk__in=filters.get("finding_ids", ()))
    if method := filters.get("method"):
        queryset = queryset.filter(result__run__operation=method)
    if labels is not None:
        queryset = queryset.filter(label__in=labels)
    person = person or filters.get("person")
    if person and person.case_id != case.pk:
        raise Http404("Person not found.")
    if person or filters.get("kind") or filters.get("evidence"):
        sources = AnalysisFindingSource.objects.filter(
            case=case, finding_id=OuterRef("pk")
        )
        if kind := filters.get("kind"):
            sources = sources.filter(kind=kind)
        if evidence := filters.get("evidence"):
            sources = sources.filter(evidence_id=evidence)
        if person:
            related = Q(pk__in=[])
            for kind in ("person-location", "text-message", "phone-call", "facetime"):
                related |= Q(
                    kind=kind,
                    evidence_id__in=person_evidence(
                        scoped_evidence(case, kind), person
                    ).values("pk"),
                )
            sources = sources.filter(related)
        queryset = queryset.filter(Exists(sources))
    return queryset.exclude(result_id__in=archived_result_ids(case)).order_by(
        "-result__run__created_at", "-result__run_id", "item_index", "pk"
    )


def resolved_findings(case, findings, *, with_content=False):
    """Resolve one page of citations; request content only for exact passage readers."""
    from core.analysis.address_estimates import require_current_geocode_reviews
    from core.analysis.source_resolution import SourceResolutionCache, resolve_inputs

    findings = list(findings)
    runs = {
        run.pk: run
        for run in AnalysisRun.objects.filter(
            case=case,
            pk__in={finding.run_id for finding in findings},
        ).only(
            "case_id",
            "operation",
            "inputs",
            "parameters",
            "status",
            "method_version",
            "created_at",
        )
    }
    cache_options = {
        "with_content": with_content,
        "active_only": True,
        "check_files": with_content,
    }
    cache = SourceResolutionCache(case, **cache_options)
    try:
        cache.prepare([source for run in runs.values() for source in run.inputs])
    except Http404, ValueError, TypeError, KeyError, forms.ValidationError:
        # A corrupt historical reference must not prevent valid neighbouring rows.
        cache = SourceResolutionCache(case, **cache_options)
    references = {}
    for reference in AnalysisFindingSource.objects.filter(
        case=case, finding__in=findings
    ):
        references.setdefault(reference.finding_id, {})[str(reference.source_id)] = (
            reference
        )
    checked = {}
    for finding in findings:
        run = runs[finding.run_id]
        if run.pk not in checked:
            try:
                sources = resolve_inputs(
                    run, case, require_current_review=False, cache=cache
                )
                warning = ""
                try:
                    require_current_geocode_reviews(run, sources)
                except AnalysisError:
                    warning = (
                        "An address estimate used by this run is no longer selected."
                    )
                checked[run.pk] = (
                    {str(source.id): source for source in sources},
                    warning,
                )
            except AnalysisError, Http404, TypeError, KeyError, ValueError:
                checked[run.pk] = (None, "")
        sources, warning = checked[run.pk]
        cited = references.get(finding.pk, {})
        unavailable = sources is None or not cited or not cited.keys() <= sources.keys()
        if not unavailable:
            unavailable = any(
                (
                    reference.kind,
                    reference.evidence_id,
                    reference.attachment_id,
                    reference.source_sha256,
                )
                != (
                    sources[key].kind,
                    sources[key].item.pk,
                    sources[key].attachment.pk if sources[key].attachment else None,
                    (sources[key].attachment or sources[key].item).sha256,
                )
                for key, reference in cited.items()
            )
        cited_sources = (
            []
            if unavailable
            else [source for key, source in sources.items() if key in cited]
        )
        try:
            for source in cited_sources:
                cache.require_file(
                    source.attachment or source.item,
                    check_storage=with_content
                    or settings.PANDECT_MEDIA_BACKEND != "r2",
                )
        except AnalysisError:
            cited_sources = []
        yield finding, run, cited_sources, warning


def finding_rows(case, findings, *, show_weak=False, navigation=None):
    """Resolve only the page, without fetching canonical result payloads."""
    rows = []
    single_citations = []
    for finding, run, cited_sources, warning in resolved_findings(case, findings):
        unavailable = not cited_sources
        url = retained_finding_url(
            case.pk,
            run,
            finding.item_index,
            show_weak=show_weak or finding.weak,
            history=navigation,
        )
        row = {
            "id": finding.pk,
            "result_id": finding.result_id,
            "item_index": finding.item_index,
            "label": "Finding unavailable" if unavailable else finding.label,
            "excerpt": "" if unavailable else finding.excerpt,
            "preview": "" if unavailable else finding.preview,
            "url": url,
            "method": OPERATIONS[run.operation].label
            if run.operation in OPERATIONS
            else run.operation,
            "created_at": run.created_at,
            "uses_ai": bool(requires_inference(run.operation, run.parameters)),
            "weak": finding.weak,
            "weak_label": (
                "Timing only"
                if run.operation == "conversation_link"
                else "Weak plate region"
            )
            if finding.weak
            else "",
            "partial": run.status == "partial",
            "unavailable": unavailable,
            "warning": warning,
            "review_reason": ""
            if unavailable
            else getattr(finding, "review_reason", ""),
            "sources": [],
        }
        if not unavailable:
            if navigation is not None:
                anchor = (
                    "sighting-links"
                    if run.operation == "sighting_group"
                    else f"finding-evidence-{finding.item_index + 1}"
                )
                row["cited_evidence_url"] = f"{url.partition('#')[0]}#{anchor}"
                if len(cited_sources) == 1:
                    single_citations.append((row, cited_sources[0]))
            row["participant_names"] = (
                participant_names(cited_sources) if row["uses_ai"] else {}
            )
            for field in ("preview", "label", "excerpt"):
                row[field] = participant_text(
                    row[field],
                    row["participant_names"],
                    operation=run.operation,
                )
            row["sources"] = [
                {
                    "source_id": str(source.id),
                    "title": source.item.title,
                    "url": source.original_url,
                    "kind": KIND_LABELS[source.kind],
                    "archived": source.item.is_archived,
                    "id": source.item.pk,
                    "sha256": source.attachment.sha256
                    if source.attachment
                    else source.item.sha256,
                }
                for source in cited_sources
            ]
            if run.operation in VALUE_HEADINGS and row["preview"]:
                value = " ".join(row["preview"].split())
                row["headline"] = value if len(value) <= 110 else value[:110] + "…"
            elif run.operation == "sessions":
                messages = [s for s in cited_sources if s.kind == "text-message"]
                if messages:
                    people = {
                        person_id: name
                        for (_, person_id), name in participant_names(messages).items()
                    }
                    names = list(people.values())
                    times = [
                        source.item.occurred_at
                        for source in messages
                        if source.item.occurred_at is not None
                    ]
                    row["headline"] = " and ".join(names[:2])
                    if len(names) > 2:
                        row["headline"] += f" and {len(names) - 2} more"
                    row["message_count"] = len(messages)
                    if times:
                        row["first_message_at"] = min(times)
                        row["last_message_at"] = max(times)
            row["more_source_count"] = max(0, len(row["sources"]) - 1)
        rows.append(row)
    if single_citations:
        context_links = citation_context_links(
            case, [source for _, source in single_citations]
        )
        for row, source in single_citations:
            row["context_link"] = context_links.get(str(source.id))
    return rows


def catalogue_page(
    case,
    params,
    *,
    person=None,
    page_parameter="page",
    labels=None,
    return_to_list=False,
    actor=None,
):
    form = CatalogueForm(params, case=case)
    valid = form.is_valid()
    filters = form.cleaned_data if valid else {}
    results = discover(case, actor, filters.get("q"), kind="finding")
    filters["finding_ids"] = results.findings
    all_findings = (
        finding_queryset(case, filters | {"weak": "1"}, person=person, labels=labels)
        if valid
        else AnalysisFinding.objects.none()
    )
    timing_only_count = (
        all_findings.filter(TIMING_ONLY_FINDINGS).count() if valid else 0
    )
    show_timing_only = filters.get("weak") == "1"
    queryset = (
        all_findings
        if show_timing_only or not valid
        else all_findings.exclude(TIMING_ONLY_FINDINGS)
    )
    by_value = filters.get("sort") == "value"
    if by_value or filters.get("evidence"):
        queryset = rank_findings(queryset, case, by_value=by_value)
    queryset = queryset.annotate(
        excerpt=F("preview"),
        run_id=F("result__run_id"),
    ).only("id", "case_id", "result_id", "item_index", "label", "weak", "preview")
    page = Paginator(queryset, PER_PAGE).get_page(params.get(page_parameter))
    query = {
        key: value for key, value in params.items() if key in form.fields and value
    }
    navigation = None
    if return_to_list:
        return_query = query | ({"page": page.number} if page.number > 1 else {})
        navigation = {"return_findings": urlencode(return_query)}
    page.object_list = finding_rows(
        case, page.object_list, show_weak=show_timing_only, navigation=navigation
    )
    if results.findings:
        for row in page.object_list:
            if not row["unavailable"]:
                row["excerpt"] = results.findings.get(str(row["id"]), row["excerpt"])
    prefix = "?" + urlencode(query) + ("&" if query else "") + page_parameter + "="
    visibility_query = query.copy()
    if show_timing_only:
        visibility_query.pop("weak", None)
    else:
        visibility_query["weak"] = "1"
    evidence_title = ""
    if evidence := filters.get("evidence"):
        for kind in [filters["kind"]] if filters.get("kind") else KINDS:
            evidence_title = (
                scoped_evidence(case, kind)
                .filter(pk=evidence)
                .values_list("title", flat=True)
                .first()
                or ""
            )
            if evidence_title:
                break
        evidence_title = evidence_title or "Unavailable selected evidence"
    return {
        "form": form,
        "filters": filters,
        "page_obj": page,
        "rows": page.object_list,
        "timing_only_count": timing_only_count,
        "search_notice": results.notice,
        "show_timing_only": show_timing_only,
        "timing_visibility_url": "?" + urlencode(visibility_query),
        "previous_url": prefix + str(page.previous_page_number())
        if page.has_previous()
        else "",
        "next_url": prefix + str(page.next_page_number()) if page.has_next() else "",
        "evidence_title": evidence_title,
        "advanced_filters": any(
            filters.get(key) for key in ("method", "kind", "person", "history", "sort")
        ),
    }
