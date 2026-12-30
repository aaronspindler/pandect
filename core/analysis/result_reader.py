"""Assemble and page saved findings from authorized versions of their sources."""

import re
from dataclasses import dataclass
from uuid import UUID

from django.core.paginator import Paginator
from django.db.models import F
from django.urls import reverse

from audio.navigation import audio_passage_url
from core.analysis.address_estimates import address_estimate
from core.analysis.catalogue import is_result_detail, is_run_detail
from core.analysis.findings import finding_row
from core.analysis.important import has_available_citations
from core.analysis.navigation import (
    FINDINGS_PER_PAGE,
    citation_context_links,
    finding_url,
    retained_finding_url,
    run_url,
)
from core.analysis.passages import original_passage_url, unavailable_passage
from core.analysis.presentation import measurement_formatter
from core.analysis.projection import is_timing_only
from core.analysis.ranking import rank_findings, review_context
from core.analysis.result_views import (
    METHOD_WARNINGS,
    focused_finding_context,
    result_view,
)
from core.analysis.sources import original_text_range
from core.evidence.citation_navigation import citation_link, citation_navigation_context
from core.evidence.source_clocks import message_event_time, reported_message_day
from core.evidence.types import KIND_LABELS
from core.important.reader import reader_context
from core.models import AnalysisArtifact, AnalysisResult, AnalysisReview
from document.analysis.presentation import (
    current_statement_results,
    verify_statement_reviews,
)
from geo.address_assessments import add_candidate_address_checks
from geo.analysis import presentation as geo_presentation
from image.analysis.metadata import display_metadata
from image.analysis.presentation import (
    finding_images,
    previews_by_result,
    visible_structure,
)
from image.previews import marked_preview_region
from phone.analysis import presentation as phone_presentation
from phone.models import CommunicationContext

SOURCE_RETURN_LABELS = {
    "document_comparison": "Back to comparison",
    "email_references": "Back to comparison",
    "exhibit_inventory": "Back to comparison",
    "event_notices": "Back to comparison",
    "email_attachments": "Back to comparison",
    "bagit_receipt": "Back to receipt",
    "droid_report": "Back to comparison",
}


@dataclass(frozen=True)
class _FindingSelection:
    entries: list
    explicit: bool
    focused: bool
    focused_id: UUID | None
    show_weak: bool
    reasons: dict
    context: dict


def _visible_entries(operation, items, query):
    indexed_findings = list(enumerate(items))
    weak_plate_indices = {
        index
        for index, finding in indexed_findings
        if operation == "plate_ocr"
        and finding.get("values", {}).get("Weak plate region") is True
    }
    timing_only_indices = {
        index
        for index, finding in indexed_findings
        if is_timing_only(operation, finding)
    }
    weak_indices = weak_plate_indices | timing_only_indices
    has_run_details = any(
        is_result_detail(operation, finding) or is_run_detail(operation, finding)
        for index, finding in indexed_findings
        if index not in weak_indices
    )
    try:
        selected_index = int(query.get("finding", "")) - 1
    except ValueError:
        selected_index = -1
    show_weak = bool(weak_indices) and (
        query.get("weak") == "1" or selected_index in weak_indices
    )
    visible_findings = [
        (index, finding)
        for index, finding in indexed_findings
        if show_weak or index not in weak_indices
    ]
    return (
        visible_findings,
        selected_index,
        show_weak,
        {
            "has_run_details": has_run_details,
            "result_pages_label": "Result pages"
            if has_run_details
            else "Finding pages",
            "result_end_pages_label": (
                "Result pages at end of results"
                if has_run_details
                else "Finding pages at end of results"
            ),
            "show_weak_regions": show_weak and bool(weak_plate_indices),
            "show_timing_only": show_weak and bool(timing_only_indices),
            "timing_only_count": len(timing_only_indices),
            "weak_region_count": len(
                {
                    str(finding.get("values", {}).get("Plate region number", index))
                    for index, finding in indexed_findings
                    if index in weak_plate_indices
                }
            ),
        },
    )


def _select_findings(case, result, operation, query):
    items = result.data.get("items", [])
    visible_findings, selected_index, show_weak, context = _visible_entries(
        operation, items, query
    )
    projected = result.findings.filter(case=case)
    if len(visible_findings) < len(items):
        projected = projected.filter(weak=False)
    matches, estimates = review_context(projected, case)
    ranked = rank_findings(projected, case, context=(matches, estimates))
    priorities = {
        index: (position, reason, pk)
        for position, (index, reason, pk) in enumerate(
            ranked.values_list("item_index", "review_reason", "pk")
        )
    }
    # Keep canonical items without a projection inspectable in saved order.
    visible_findings.sort(
        key=lambda entry: priorities.get(entry[0], (len(priorities), ""))[0]
    )
    selected_position = next(
        (
            position
            for position, (index, _) in enumerate(visible_findings)
            if index == selected_index
        ),
        None,
    )
    findings = Paginator(visible_findings, FINDINGS_PER_PAGE)
    finding_page = findings.get_page(
        selected_position // FINDINGS_PER_PAGE + 1
        if selected_position is not None
        else query.get("page")
    )
    focused = selected_position is not None or (
        findings.count == 1 and operation != "style_profiles"
    )
    entries = finding_page.object_list
    if selected_position is not None:
        entries = [entries[selected_position % FINDINGS_PER_PAGE]]
    focused_id = None
    if focused and entries and (priority := priorities.get(entries[0][0])):
        _, reason, focused_id = priority
        if reason and focused_id in matches:
            match_kind, digest = matches[focused_id]
            context["review_followup"] = (
                "Compare matching sources",
                reverse(
                    "core:analysis:connections",
                    args=[case.pk],
                    query={"identifier": match_kind, "key": digest},
                ),
            )
        elif reason and focused_id in estimates:
            context["review_followup"] = (
                "Open analysis that used this estimate",
                reverse("core:analysis:detail", args=[case.pk, estimates[focused_id]]),
            )
    return _FindingSelection(
        entries=entries,
        explicit=selected_position is not None,
        focused=focused,
        focused_id=focused_id,
        show_weak=show_weak,
        reasons={
            index: priorities[index][1] for index, _ in entries if index in priorities
        },
        context=context | {"finding_page": finding_page},
    )


class ResultReader:
    """Render one saved result against its already authorized sources."""

    def __init__(
        self, request, case, run, sources, *, result, history, finding_history
    ):
        self.request = request
        self.case = case
        self.run = run
        self.sources = sources
        self.source_map = {str(source.id): source for source in sources}
        self.result = result
        self.history = history
        self.finding_history = finding_history
        self.selection = _select_findings(case, result, run.operation, request.GET)
        self._load_references()

    def context(self):
        context = (
            citation_navigation_context(
                self.request, reader_path=run_url(self.case.pk, self.run.pk)
            )
            | self.selection.context
        )
        if self.selection.focused:
            self._add_reader_links(context)
        entries = [
            (
                index,
                {"label": "Source unavailable"}
                if unavailable_passage(self.run.operation, finding, self.source_map)
                else finding,
            )
            for index, finding in self.selection.entries
        ]
        formatter = measurement_formatter(
            [finding.get("values", {}) for _, finding in entries],
            case=self.case,
            sources=self.sources,
            query=self.request.GET,
        )
        if self.run.operation == "ocr":
            context["layout"] = visible_structure(
                self.result,
                self.source_map,
                self.previews,
                self.request.GET,
                self.finding_history,
                entries[0][1] if self.selection.explicit else None,
            )
        items = [
            self._finding_detail(index, finding, formatter)
            for index, finding in entries
        ]
        if self.run.operation == "native_text":
            verify_statement_reviews(items, self.result.data.get("items", []))
            if any(item.get("transactions") for item in items):
                context["current_statement"] = (
                    current_statement_results(self.case)
                    .filter(pk=self.result.pk)
                    .exists()
                )
        if self.run.operation == "geocode_locations":
            _add_estimate_decisions(
                self.case,
                self.result,
                items,
                self.source_map,
                focused=self.selection.focused,
            )
        groups, template = result_view(
            self.run.operation, items, formatter, query=self.request.GET
        )
        result_warnings = [
            warning
            for warning in self.result.data.get("warnings") or ()
            if warning not in METHOD_WARNINGS
        ]
        run_query = self.finding_history | (
            {"weak": 1} if self.selection.show_weak else {}
        )
        review_query = run_query
        if self.selection.focused and context.get("citation_reader_url"):
            review_query = run_query | {
                "source_return": self.request.GET["source_return"]
            }
        map_points = (
            geo_presentation.map_points(self.run.operation, items)
            if self.run.operation in geo_presentation.PRIMARY_FIELDS
            else []
        )
        if self.selection.focused:
            self._add_focused_finding(context, items[0], result_warnings, map_points)
        metrics = self.result.data.get("metrics", {})
        return context | {
            "result": self.result,
            "result_groups": groups,
            "result_template": template,
            "run_query": run_query,
            "review_query": review_query,
            "map_points": map_points,
            "position_plot": len({(p["latitude"], p["longitude"]) for p in map_points})
            > 1,
            "position_map_available": any(point["plottable"] for point in map_points),
            "data": self.result.data,
            "result_warnings": result_warnings,
            "metrics": measurement_formatter(
                metrics,
                case=self.case,
                sources=self.sources,
                query=self.request.GET,
            )(metrics),
            "items": items,
            "focused_finding": self.selection.focused,
            "metadata_result": self.run.operation
            in {"image_metadata", "audio_metadata"},
            "reference_snapshots": self.snapshots,
        }

    def _load_references(self):
        artifacts = self.result.artifacts.filter(case=self.case)
        self.previews = (
            previews_by_result(self.case, artifacts).get(self.result.pk, {})
            if self.run.operation in {"ocr", "plate_ocr", "qr_codes"}
            or self.selection.focused
            else {}
        )
        self.snapshots = list(
            artifacts.filter(kind=AnalysisArtifact.Kind.GEOGRAPHIC_REFERENCE)
        )
        self.references = {
            snapshot.metadata.get("reference_key"): snapshot
            for snapshot in self.snapshots
        }
        self.prior_runs = {
            str(pk): run_id
            for pk, run_id in AnalysisResult.objects.filter(
                case=self.case,
                run__case=self.case,
                pk__in=[
                    ref["result_id"]
                    for ref in self.run.parameters.get("finding_refs", [])
                ],
            ).values_list("pk", "run_id")
        }

    def _add_reader_links(self, context):
        index, finding = self.selection.entries[0]
        if self.selection.focused_id and "return_findings" in self.history:
            context["findings_anchor"] = f"#finding-{self.selection.focused_id}"
        if self.run.operation in {"sessions", "session_summaries"}:
            from phone.conversation_instances import result_instance_url

            context["instance_url"] = result_instance_url(
                self.case,
                self.run,
                index,
                self.result.data.get("items", []),
                self.sources,
            )
        if self.run.operation != "sighting_group" and has_available_citations(
            self.run.operation, finding, self.source_map
        ):
            source_url = retained_finding_url(
                self.case.pk,
                self.run,
                index,
                show_weak=self.selection.show_weak,
                history=self.history,
            )
            context.update(
                reader_context(
                    self.request,
                    self.case,
                    finding_result=self.result,
                    item_index=index,
                    source_url=context.get("citation_reader_url") or source_url,
                )
            )

    def _add_focused_finding(self, context, item, result_warnings, map_points):
        context["finding_citation_origin"] = context.get(
            "citation_reader_url"
        ) or retained_finding_url(
            self.case.pk,
            self.run,
            item["index"],
            show_weak=self.selection.show_weak,
            history=self.finding_history,
        )
        _add_import_rows(self.case, item, self.source_map)
        context.update(
            focused_finding_context(
                self.run.operation, item, self.result.data, result_warnings
            )
        )
        layout = context.get("layout", {})
        context["has_cited_evidence"] = any(
            item.get(key)
            for key in (
                "display_sources",
                "messages",
                "candidate_body",
                "prior_finding_links",
                "prepared_preview",
                "preview",
                "recording_url",
                "reference_snapshot",
            )
        ) or bool(map_points or layout.get("first_source") or layout.get("source"))

    def _finding_detail(self, index, finding, formatter):
        row = finding_row(
            finding,
            index,
            self.case,
            self.run,
            show_weak=self.selection.show_weak,
            history=self.finding_history,
            sources=self.sources,
            review_reason=self.selection.reasons.get(index, ""),
        )
        item = finding | row
        item["prior_finding_links"] = [
            citation
            | {
                "url": finding_url(
                    self.case.pk,
                    self.prior_runs[citation["result_id"]],
                    citation["item_index"],
                )
            }
            for citation in finding.get("finding_citations", [])
            if citation.get("result_id") in self.prior_runs
        ]
        values = item.get("values", {})
        if (
            self.run.operation == "image_metadata"
            and item["label"] == "Decoded image and metadata claims"
        ):
            values = display_metadata(values)
        item["measurements"] = formatter(values, duplicate_text=item.get("text", ""))
        item["plate_candidate"] = self.run.operation == "plate_ocr"
        item.update(finding_images(finding, row["index"], self.previews))
        show_excerpt = self.run.operation in {
            "entities",
            "identifier_link",
            "copied_text",
            "source_dependence",
            "text_topics",
            "content_events",
            "message_leads",
            "session_summaries",
            "conversation_link",
            "recording_comparison",
        } or (self.selection.focused and self.run.operation == "question_synthesis")
        links = [
            self._source_link(item, source_id, values, show_excerpt)
            for source_id in item.get("source_ids", [])
            if source_id in self.source_map
        ]
        item["sources"] = links
        back_label = SOURCE_RETURN_LABELS.get(self.run.operation)
        if back_label and not self.selection.focused:
            origin = f"{self.request.get_full_path()}#finding-link-{item['number']}"
            for link in links:
                for position in link.get("more_positions", []):
                    position["url"] = citation_link(
                        position["url"], origin, self.case.pk, back_label
                    )
                for key in ("url", "original_url"):
                    link[key] = citation_link(
                        link[key], origin, self.case.pk, back_label
                    )
        if self.selection.focused:
            context_links = citation_context_links(
                self.case, [self.source_map[link["id"]] for link in links]
            )
            for link in links:
                link["context_link"] = context_links.get(link["id"])
        if self.run.operation == "journey_claims":
            from geo.journey_claim_readers import comparison_sources

            item["comparison_links"] = comparison_sources(
                item, self.run, self.source_map, history=self.history
            )
        reference_key = values.get("Reference snapshot")
        reference = (
            self.references.get(reference_key)
            if isinstance(reference_key, str)
            else None
        )
        if reference is not None:
            item["reference_snapshot"] = reference
        return item

    def _source_link(self, item, source_id, values, show_excerpt):
        source = self.source_map[source_id]
        anchors = [
            x for x in item.get("anchors", []) if x.get("source_id") == source_id
        ]
        url, original_url, display_anchors, interval, audio_passages = citation_targets(
            item,
            source,
            anchors,
            operation=self.run.operation,
            result_id=self.result.pk,
            focused_id=self.selection.focused_id,
            focused=self.selection.focused,
        )
        link = {
            "id": source_id,
            "label": source.item.title,
            "kind_label": KIND_LABELS[source.kind],
            "attachment_label": phone_presentation.addition_label(
                source, self.run.operation
            ),
            "url": url,
            "anchors": display_anchors,
            "excerpt": source_excerpt(source, anchors) if show_excerpt else "",
            "reviewed_coordinates": source.derived_coordinates
            if getattr(source.item, "latitude", None) is not None
            else None,
            "derived": bool(source.derived_result_id),
            "derived_label": "Selected geographic estimate"
            if source.derived_coordinates is not None
            else "Exact selected extraction version",
            "original_url": original_url if source.derived_result_id else None,
            "audio_passages": audio_passages,
            "coordinates": source.coordinates,
            "coordinate_label": (
                "Address estimate"
                if getattr(source.item, "latitude", None) is None
                else "Reported coordinates"
            ),
            "observed_at": getattr(source.item, "observed_at", None),
        }
        if self.run.operation in {"email_references", "exhibit_inventory"}:
            from document.analysis.presentation import reference_links

            if positions := reference_links(source, anchors):
                link["url"] = positions[0]["url"]
                link["label"] += " · " + positions[0]["label"]
                link["more_positions"] = positions[1:]
        if self.run.operation == "recording_comparison" and source.derived_result_id:
            link["label"] = f"Transcript {source.derived_result_id[:8]}"
            link["derived_label"] = source.item.title
        if (
            self.selection.focused
            and self.run.operation == "message_leads"
            and source.kind == "text-message"
        ):
            message = source.item
            sent_at = message_event_time(message)
            link.update(
                reported_sender=str(message.sender),
                reported_destination=str(message.recipient)
                if message.recipient_id
                else f"Group export · {message.group_source.title}",
                sent_at=sent_at,
                reported_day=None if sent_at else reported_message_day(message),
            )
        if (
            self.run.operation == "image_similarity"
            and self.run.status != "unsupported"
        ):
            preview = reverse(
                "core:evidence:preview", args=[self.case.pk, "image", source.item.pk]
            )
            region = anchors[0].get("region") if anchors else None
            link["image_preview"] = marked_preview_region(preview, region) or {
                "url": preview
            }
        self._add_recording(item, source, source_id, interval, values)
        return link

    def _add_recording(self, item, source, source_id, interval, values):
        if (
            source.kind == "audio" or (source.attachment and source.attachment.file)
        ) and (interval is not None or "Decoded duration (seconds)" in values):
            item["recording_url"] = reverse(
                "core:analysis:audio",
                kwargs={
                    "case_id": self.case.pk,
                    "run_id": self.run.pk,
                    "source_id": source_id,
                },
            )
            if interval is not None:
                start, end = interval["start_seconds"], interval["end_seconds"]
                item.update(
                    start_seconds=start,
                    end_seconds=end,
                    audio_url=f"{item['recording_url']}#t={start},{end}",
                )


def citation_targets(
    item, source, anchors, *, operation, result_id, focused_id, focused
):
    """Resolve a citation to the same page, passage or interval across readers."""
    url = source.url
    display_anchors = list(anchors)
    cited_passages = []
    for anchor in anchors:
        if source.derived_run_id and anchor.get("extraction_ranges"):
            first = anchor["extraction_ranges"][0]
            url = finding_url(
                source.item.case_id, source.derived_run_id, first["finding_index"]
            )
            for part in anchor["extraction_ranges"]:
                for original in part.get("original_anchors", []):
                    display_anchors.append(original)
                    cited_passages.append((part["finding_index"], original))
    original_url = source.original_url if source.derived_result_id else url
    audio_passages = []
    interval = next(
        (anchor for anchor in display_anchors if "start_seconds" in anchor),
        None,
    )
    if source.kind == "document":
        if operation == "email_attachments" and len(anchors) == 1:
            path = anchors[0].get("email_part")
            if isinstance(path, str) and re.fullmatch(
                r"[1-9][0-9]{0,2}(?:\.[1-9][0-9]{0,2}){0,10}", path
            ):
                original_url += f"?email_part={path}#email-part-{path}"
                url = original_url
        pages = {anchor["page"] for anchor in display_anchors if anchor.get("page")}
        if len(pages) == 1:
            original_url += f"?document_page={pages.pop()}#document-preview"
            if source.derived_result_id is None:
                url = original_url
    elif (
        focused_id
        and not interval
        and len(item["source_ids"]) == 1
        and source.has_original_text
    ):
        if original_text_range(source, item, operation):
            url = original_passage_url(source, focused_id)
    elif (
        operation == "claim_comparison"
        and item.get("label") == "Source claim"
        and source.kind == "text-message"
        and (span := original_text_range(source, item, operation))
    ):
        # The selected claim is run context and has no projected finding ID.
        url = f"{url}?passage={span[0]}-{span[1]}#cited-passage"
    elif (
        (focused or operation == "event_notices")
        and source.kind == "text"
        and source.derived_result_id is None
    ):
        for anchor in anchors:
            field = anchor.get("capture_field")
            if operation == "event_notices" and field in ("published", "collected"):
                url = f"{url}?info=1#capture-{field}"
                break
            start, end = anchor.get("start"), anchor.get("end")
            if type(start) is int and type(end) is int and 0 <= start < end:
                url = reverse(
                    "core:evidence:detail",
                    args=[source.item.case_id, source.kind, source.item.pk],
                    query={"passage": f"{start}-{end}"},
                    fragment="cited-passage",
                )
                break
    elif (
        focused
        and interval
        and (source.kind == "audio" or (source.attachment and source.attachment.file))
    ):
        transcript_id = source.derived_result_id
        if operation == "transcription" and not source.derived_result_id:
            transcript_id = result_id
        audio_passages = _recording_passages(
            original_url,
            cited_passages or [(item["index"], anchor) for anchor in anchors],
            transcript_id,
        )
        if audio_passages:
            original_url = audio_passages[0]["url"]
            if source.derived_result_id is None:
                url = original_url
    return url, original_url, display_anchors, interval, audio_passages


def _add_estimate_decisions(case, result, items, source_map, *, focused):
    decisions = (
        result.reviews.filter(
            case=case, item_index__in=[item["index"] for item in items]
        )
        .order_by("item_index", "-created_at", "id")
        .distinct("item_index")
        .values_list("item_index", "decision")
    )
    in_use = {
        index
        for index, decision in decisions
        if decision == AnalysisReview.Decision.ACCEPTED
    }
    for item in items:
        item["can_select_estimate"] = address_estimate(item) is not None
        item["estimate_in_use"] = item["index"] in in_use
    if focused:
        add_candidate_address_checks(case, result, items, source_map)


def _recording_passages(url, cited_passages, transcript_id):
    passages = {}
    for cue, anchor in cited_passages:
        start, end = anchor.get("start_seconds"), anchor.get("end_seconds")
        if type(start) not in (int, float) or type(end) not in (int, float):
            continue
        if not 0 <= start < end < 10_000_000_000:
            continue
        passages.setdefault(
            (start, end),
            {
                "start": start,
                "end": end,
                "url": audio_passage_url(
                    url, start, end, result_id=transcript_id, cue=cue
                ),
            },
        )
    return [passages[key] for key in sorted(passages)]


def source_excerpt(source, anchors):
    for anchor in anchors:
        start, end = anchor.get("start"), anchor.get("end")
        if (
            type(start) is int
            and type(end) is int
            and 0 <= start < end <= len(source.text)
        ):
            return source.text[start : min(end, start + 320)] + (
                "…" if end - start > 320 else ""
            )
    return ""


def _add_import_rows(case, item, source_map):
    message_ids = {
        source["id"]: source_map[source["id"]].item.pk
        for source in item["sources"]
        if source_map[source["id"]].kind == "text-message"
    }
    if message_ids:
        rows = dict(
            CommunicationContext.objects.filter(
                case=case,
                source_document__case=case,
                source_sha256=F("source_document__sha256"),
                primary_message_id__in=message_ids.values(),
            ).values_list("primary_message_id", "source_row")
        )
        for source in item["sources"]:
            source["import_row"] = rows.get(message_ids.get(source["id"]))
