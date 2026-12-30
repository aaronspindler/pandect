"""Complete, case-scoped browsing of retained finding projections."""

from urllib.parse import urlencode

from django import forms
from django.apps import apps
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
from django.db.models.functions import Cast, Greatest, StrIndex, Substr
from django.http import Http404
from django.utils import timezone

from core.analysis.address_estimates import address_estimate
from core.analysis.catalogue_policy_v1 import (
    REPORT_OPERATIONS,
    RUN_DETAIL_OPERATIONS,
    is_result_detail,
    is_run_detail,
    materialize_catalogue_visibility,
)
from core.analysis.errors import AnalysisError
from core.analysis.execution import requires_inference
from core.analysis.navigation import citation_context_links, retained_finding_url
from core.analysis.operations import OPERATIONS
from core.analysis.passages import (
    add_passage_link,
    needs_passage_content,
    with_cited_original_text,
)
from core.analysis.presentation import participant_names, participant_text
from core.analysis.projection import is_timing_only
from core.analysis.published import (
    IDENTIFIER_WARNINGS,
    SUCCESSFUL,
    archived_result_ids,
    earlier_identifier_rules,
    earlier_plate_warning,
    latest_successful_run_id,
    latest_successful_run_ids,
    unqualified_identifiers,
)
from core.analysis.ranking import rank_findings
from core.analysis.report_suggestions_v1 import (
    publish_details,
    publish_rows,
    search_details_query,
)
from core.analysis.sources import original_text_range
from core.evidence.queries import person_evidence, scoped_evidence
from core.evidence.source_clocks import message_event_time
from core.evidence.types import KIND_LABELS, KINDS
from core.models import (
    AnalysisFinding,
    AnalysisFindingSource,
    AnalysisRun,
    ImportantItem,
)
from people.choices import set_record_choices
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


def raw_finding_item(data_field="result__data"):
    """Fetch a single canonical item without loading the rest of the result."""
    return Func(
        F(data_field),
        Value("items"),
        Cast(F("item_index"), TextField()),
        function="jsonb_extract_path",
        output_field=JSONField(),
    )


def _passage_items(case, findings, runs):
    """Fetch only missing canonical items that need an exact quotation check."""
    items = {
        finding.pk: getattr(finding, "raw_item", None)
        for finding in findings
        if needs_passage_content(runs[finding.run_id].operation, finding.label)
    }
    if missing := [key for key, item in items.items() if item is None]:
        items.update(
            AnalysisFinding.objects.filter(
                case=case, result__case=case, result__run__case=case, pk__in=missing
            ).values_list("pk", raw_finding_item())
        )
    return items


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
    if publish_rows(apps, result, items, inputs):
        materialize_catalogue_visibility(result.findings.all())
    publish_details(apps, result)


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
        set_record_choices(self.fields["person"], Person.objects.filter(case=case))


class CatalogueForm(FindingScopeForm):
    q = forms.CharField(
        label="Search findings",
        required=False,
        max_length=200,
        widget=forms.SearchInput(attrs={"placeholder": "Search findings"}),
    )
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
            .exclude(operation__in=(*OPERATIONS, "identifier_link"))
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


def identifier_queryset(case, filters):
    """Apply the same exclusions to comparison, ranking and link review."""
    return (
        finding_queryset(case, filters)
        .exclude(match_kind="")
        .exclude(unqualified_identifiers(case))
    )


def finding_queryset(
    case,
    filters,
    *,
    person=None,
    labels=None,
    include_run_details=False,
    include_search_details=False,
    through=None,
    case_wide_latest=False,
):
    """Return filtered items before pagination."""
    visibility = [AnalysisFinding.CatalogueVisibility.FINDING]
    if include_run_details:
        visibility.append(AnalysisFinding.CatalogueVisibility.RUN_DETAIL)
    queryset = AnalysisFinding.objects.filter(
        case=case,
        result__case=case,
        result__run__case=case,
        result__run__status__in=SUCCESSFUL,
        hidden_from_catalogue=False,
    ).filter(
        Q(result__run__previous_run__isnull=True)
        | Q(result__run__previous_run__case=case)
    )
    visible = Q(catalogue_visibility__in=visibility)
    if include_search_details:
        queryset = queryset.alias(search_item=raw_finding_item())
        visible |= search_details_query()
        # Geocoding publishes its coordinate candidates as run details. Keep
        # them out of ordinary Findings and exclude lookup diagnostics.
        visible |= Q(
            catalogue_visibility=AnalysisFinding.CatalogueVisibility.RUN_DETAIL,
            result__run__operation="geocode_locations",
            search_item__values__has_keys=["latitude", "longitude"],
        )
    queryset = queryset.filter(visible)
    if filters.get("history") != "all":
        if case_wide_latest:
            queryset = queryset.filter(
                result__run_id__in=latest_successful_run_ids(case)
            )
        else:
            queryset = queryset.filter(
                result__run_id=latest_successful_run_id(
                    case, "result__run__equivalence_key"
                )
            )
    if filters.get("weak") != "1":
        queryset = queryset.exclude(TIMING_ONLY_FINDINGS)
    if query := filters.get("q"):
        if "finding_ids" in filters:
            queryset = queryset.filter(pk__in=filters["finding_ids"])
        else:
            # The latest/all-runs scope belongs to this catalogue. Use its retained
            # field projection so earlier results are searchable when requested.
            from core.case_search.exact import fold

            queryset = queryset.alias(matching_text=fold("search_text")).filter(
                matching_text__contains=query.casefold()
            )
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
    # Search verifies the complete input set, including imported children
    # whose source export has been withdrawn since the question's cutoff.
    unavailable = archived_result_ids(
        case, through=through, include_imports=include_search_details
    )
    return queryset.exclude(result_id__in=unavailable).order_by(
        "-result__run__created_at", "-result__run_id", "item_index", "pk"
    )


def resolved_findings(
    case, findings, *, with_content=False, references_only=False, through=None
):
    """Resolve a page of citations. Reference-only views defer storage to the reader."""
    from core.analysis.address_estimates import require_current_geocode_reviews
    from core.analysis.important import has_available_citations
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
    passages = _passage_items(case, findings, runs)
    passage_runs = {
        finding.run_id
        for finding in findings
        if not with_content and finding.pk in passages
    }
    if references_only and not with_content:
        # The graph verifies retained passage digests even without a time claim.
        passage_runs.update(
            run.pk for run in runs.values() if needs_passage_content(run.operation)
        )
    # Check parent exports at the requested cutoff, including indirect inputs.
    if references_only and through is None:
        through = timezone.now()
    cache_options = {
        "with_content": with_content,
        "active_only": True,
        "check_files": with_content,
        "through": through,
    }
    page_cache = SourceResolutionCache(case, **cache_options)
    passage_cache = SourceResolutionCache(
        case, active_only=True, check_files=False, through=through
    )
    try:
        page_cache.prepare(
            [
                source
                for run in runs.values()
                if run.pk not in passage_runs
                for source in run.inputs
            ]
        )
    except Http404, ValueError, TypeError, KeyError, forms.ValidationError:
        # A corrupt historical reference must not prevent valid neighbouring rows.
        page_cache = SourceResolutionCache(case, **cache_options)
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
        cache = passage_cache if run.pk in passage_runs else page_cache
        if run.pk not in checked:
            try:
                sources = resolve_inputs(
                    run, case, require_current_review=False, cache=cache
                )
                if references_only:
                    # A required input can be outside the visible citation window.
                    if len({source.id for source in sources}) != len(sources):
                        raise AnalysisError("source_changed")
                    for source in sources:
                        cache.require_file(
                            source.attachment or source.item, check_storage=False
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
            except (
                AnalysisError,
                AttributeError,
                Http404,
                TypeError,
                KeyError,
                ValueError,
            ):
                checked[run.pk] = (None, "")
        sources, warning = checked[run.pk]
        if not warning and earlier_identifier_rules(run):
            warning = IDENTIFIER_WARNINGS.get(finding.label, "")
        if not warning:
            warning = earlier_plate_warning(run)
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
        if not unavailable and finding.pk in passages:
            item = passages[finding.pk]
            unavailable = (
                not has_available_citations(run.operation, item, sources)
                or item["label"] != finding.label
                or set(item["source_ids"]) != cited.keys()
            )
        cited_sources = (
            []
            if unavailable
            else [source for key, source in sources.items() if key in cited]
        )
        if not references_only:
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


def cited_original_range(case, kind, item, finding_id, *, attachment=None):
    """Recheck a direct link on demand, including the version read by this request."""
    findings = (
        # Date references are inspectable run details outside the catalogue.
        finding_queryset(
            case, {"history": "all", "weak": "1"}, include_run_details=True
        )
        .filter(
            pk=finding_id,
            sources__case=case,
            sources__kind=kind,
            sources__evidence_id=item.pk,
        )
        .annotate(raw_item=raw_finding_item(), run_id=F("result__run_id"))
        .only("id", "result_id", "item_index", "label")
    )
    resolved = resolved_findings(case, findings)
    for finding, run, sources, _ in with_cited_original_text(case, resolved):
        if len(sources) != 1:
            return None
        source = sources[0]
        if (
            not source.has_original_text
            or source.item != item
            or source.item.sha256 != item.sha256
            or source.attachment != attachment
            or source.text != (attachment.transcript if attachment else item.body)
        ):
            return None
        return original_text_range(source, finding.raw_item, run.operation)
    return None


def marked_finding(case):
    return Exists(
        ImportantItem.objects.filter(
            case=case,
            marked_at__isnull=False,
            finding_result_id=OuterRef("result_id"),
            item_index=OuterRef("item_index"),
        )
    )


def finding_rows(case, findings, *, show_weak=False, navigation=None, comparison=False):
    """Present a page of verified previews without loading entire finding results."""
    rows = []
    single_citations = []
    resolved = resolved_findings(case, findings)
    if comparison:
        resolved = with_cited_original_text(case, resolved)
    for finding, run, cited_sources, warning in resolved:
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
            "important": getattr(finding, "important", False),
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
                        instant
                        for source in messages
                        if (instant := message_event_time(source.item)) is not None
                    ]
                    row["headline"] = " and ".join(names[:2])
                    if len(names) > 2:
                        row["headline"] += f" and {len(names) - 2} more"
                    row["message_count"] = len(messages)
                    if times:
                        row["first_message_at"] = min(times)
                        row["last_message_at"] = max(times)
            row["more_source_count"] = max(0, len(row["sources"]) - 1)
            if navigation is not None:
                anchor = (
                    "sighting-links"
                    if run.operation == "sighting_group"
                    else f"finding-evidence-{finding.item_index + 1}"
                )
                row["cited_evidence_url"] = f"{url.partition('#')[0]}#{anchor}"
                if len(cited_sources) == 1:
                    single_citations.append((row, cited_sources[0]))
                    add_passage_link(
                        row, finding, run, cited_sources[0], comparison=comparison
                    )
                    if comparison and run.operation == "entities":
                        row["identifier_run"] = run
                        row["identifier_input"] = next(
                            entry
                            for entry in run.inputs
                            if entry["id"] == cited_sources[0].id
                        )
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
    case_wide = (
        person is None
        and labels is None
        and not any(
            filters.get(field)
            for field in ("q", "method", "kind", "evidence", "person")
        )
    )
    all_findings = (
        finding_queryset(
            case,
            filters | {"weak": "1"},
            person=person,
            labels=labels,
            case_wide_latest=case_wide,
        )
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
    excerpt = F("preview")
    if valid and (term := filters.get("q")):
        offset = StrIndex("matching_text", Value(term.casefold()))
        excerpt = Substr("search_text", Greatest(offset - 80, Value(1)), 300)
    queryset = queryset.annotate(
        excerpt=excerpt,
        run_id=F("result__run_id"),
        important=marked_finding(case),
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
    structured_filters = any(
        filters.get(key) for key in ("method", "kind", "person", "history")
    )
    return {
        "form": form,
        "filters": filters,
        "page_obj": page,
        "rows": page.object_list,
        "timing_only_count": timing_only_count,
        "show_timing_only": show_timing_only,
        "timing_visibility_url": "?" + urlencode(visibility_query),
        "pagination_query": query,
        "evidence_title": evidence_title,
        "structured_filters": structured_filters,
        "advanced_filters": structured_filters or bool(filters.get("sort")),
    }
