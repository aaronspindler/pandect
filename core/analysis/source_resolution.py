"""Reopen exact retained analysis sources and validate their dependencies."""

import hashlib
from copy import copy
from itertools import batched

from django.core.exceptions import ValidationError
from django.db.models import Q
from django.db.models.fields.json import KeyTextTransform
from django.http import Http404

from cases.permissions import get_case_for_verified_user
from core.analysis.batch_progress import preparation_error_code
from core.analysis.dependencies import validate_references
from core.analysis.errors import AnalysisError
from core.analysis.operations import PAIR_MESSAGE_OPERATIONS, SCREENSHOT_MESSAGES
from core.analysis.published import published_passages
from core.analysis.source_limits import check_operation_source_limits
from core.analysis.sources import Source
from core.evidence.queries import active_at_cutoff, scoped_evidence, text_sha256
from core.evidence.source_clocks import message_event_clock
from core.evidence.types import CALL_KINDS, KINDS
from core.models import AnalysisResult
from core.storage import original_exists, private_file
from document.analysis import attachments, bagit, droid, references, travel
from phone.models import CallEvidenceAttachment


def _with_extraction_digest(results):
    # Preserve item order, source anchors and exact text, even on metadata reads.
    return results.alias(extraction_items=KeyTextTransform("items", "data")).annotate(
        extraction_sha256=text_sha256("extraction_items")
    )


def pin_extractions(case, inputs, key):
    versions = [entry["result_id"] for entry in inputs if entry.get("result_id")]
    if not versions:
        return
    results = AnalysisResult.objects.filter(case=case, run__case=case, pk__in=versions)
    digests = {
        str(pk): digest
        for pk, digest in _with_extraction_digest(results).values_list(
            "pk", "extraction_sha256"
        )
    }
    for entry in inputs:
        if entry.get("result_id"):
            entry[key] = digests.get(entry["result_id"])


REVIEW_CHECKS = dict.fromkeys(references.OPERATIONS, references.verify_originals) | {
    "email_attachments": attachments.verify_originals,
    "bagit_receipt": bagit.verify_originals,
    "droid_report": droid.verify_originals,
    "travel_history": travel.verify_originals,
}


class SourceResolutionCache:
    """Request-local source lookups; display readers need no complete text bodies."""

    def __init__(
        self,
        case,
        *,
        with_content=True,
        active_only=False,
        check_files=True,
        through=None,
        strict_storage=False,
        defer_files=False,
    ):
        self.case = case
        self.with_content = with_content
        self.active_only = active_only
        self.check_files = check_files
        self.through = through
        self.strict_storage = strict_storage
        self.deferred_files = [] if defer_files else None
        self.originals = {}
        self.attachments = {}
        self.prior_results = {}
        self.validated_originals = set()
        self.file_availability = {}
        self.finding_results = {}
        self.finding_dependency_heights = {}
        self.finding_dependency_stack = set()

    def for_prepared_run(self):
        """Share checked originals without retaining a run's additional sources."""
        cache = SourceResolutionCache(self.case, active_only=True)
        cache.originals = self.originals.copy()
        cache.attachments = self.attachments.copy()
        cache.validated_originals = self.validated_originals.copy()
        cache.file_availability = self.file_availability.copy()
        return cache

    def prepare(self, selections):
        by_kind = {}
        for selected in selections:
            if (
                not isinstance(selected, dict)
                or not selected.get("kind")
                or not selected.get("evidence_id")
            ):
                continue
            key = (selected["kind"], selected["evidence_id"])
            if key not in self.originals:
                by_kind.setdefault(key[0], set()).add(key[1])
        for kind, ids in by_kind.items():
            if kind not in KINDS:
                continue
            for chunk in batched(ids, 500, strict=False):
                query = scoped_evidence(self.case, kind).filter(pk__in=chunk)
                if self.through and self.active_only:
                    query = active_at_cutoff(query, kind, self.through)
                elif self.through:
                    query = query.filter(created_at__lte=self.through)
                if kind in {"text-message", "phone-call", "facetime"}:
                    query = query.select_related("sender", "recipient")
                if self.with_content and kind == "text-message":
                    # Read source clock provenance once per batch without the
                    # potentially large export manifests.
                    query = query.select_related(
                        "communication_context__source_document"
                    ).defer(
                        "communication_context__participants",
                        "communication_context__account_identifiers",
                        "communication_context__attachments",
                        "communication_context__source_context",
                    )
                if not self.with_content and kind in {"text", "text-message"}:
                    query = query.defer("body")
                    if kind == "text":
                        query = query.annotate(content_sha256=text_sha256("body"))
                    else:
                        query = query.annotate(
                            reported_at=message_event_clock(
                                self.case, through=self.through
                            )
                        )
                self.originals.update({(kind, key): None for key in chunk})
                self.originals.update({(kind, str(item.pk)): item for item in query})
        additions = {
            selected["attachment_id"]
            for selected in selections
            if isinstance(selected, dict)
            and selected.get("attachment_id")
            and selected["attachment_id"] not in self.attachments
        }
        for chunk in batched(additions, 500, strict=False):
            query = CallEvidenceAttachment.objects.filter(case=self.case, pk__in=chunk)
            if self.through:
                query = query.filter(created_at__lte=self.through)
            if not self.with_content:
                query = query.defer("transcript").annotate(
                    has_transcript=~Q(transcript="")
                )
            self.attachments.update(dict.fromkeys(chunk))
            self.attachments.update({str(item.pk): item for item in query})

    def original(self, selected):
        item = self.originals.get((selected["kind"], selected["evidence_id"]))
        if item is None:
            raise Http404("Source not found.")
        if self.active_only and item.is_archived:
            raise AnalysisError("source_archived")
        attachment_id = selected.get("attachment_id")
        if not attachment_id:
            return item, None
        attachment = self.attachments.get(attachment_id)
        parent = {"phone-call": "phone_call_id", "facetime": "facetime_id"}.get(
            selected["kind"]
        )
        if not parent or attachment is None or getattr(attachment, parent) != item.pk:
            raise Http404("Source not found.")
        return item, attachment

    def remember_verified_file(self, record):
        """Remember only the exact storage key, never the earlier database row."""
        original = private_file(record, self.case.pk)
        self.file_availability[id(original.storage), original.name] = True

    def require_file(self, record, *, check_storage=True):
        if not getattr(record, "file", None):
            return
        if check_storage and self.deferred_files is not None:
            self.deferred_files.append(record)
            return
        try:
            original = private_file(record, self.case.pk)
            if not check_storage:
                return
            key = (id(original.storage), original.name)
            if key not in self.file_availability:
                self.file_availability[key] = original_exists(
                    original, strict=self.strict_storage
                )
        except FileNotFoundError, Http404:
            raise AnalysisError("source_unavailable") from None
        if not self.file_availability[key]:
            raise AnalysisError("source_unavailable")

    def check_deferred_files(self):
        records, self.deferred_files = self.deferred_files, None
        for record in records:
            self.require_file(record)


def _check_claim_extractions(case, sources, prior_results):
    # Claims store an interpretation and ranges, not the quoted text. Compare
    # any separately retained passages without reading a second copy of them.
    versions = {s.derived_result_id for s in sources if s.derived_result_id}
    passages = published_passages(case).filter(result_id__in=versions)
    hashes = passages.values_list("result_id", "item_index", text_sha256("text"))
    for result_id, index, digest in hashes.iterator(chunk_size=500):
        items = prior_results[str(result_id)].data.get("items", [])
        text = items[index].get("text") if index < len(items) else None
        if (
            not isinstance(text, str)
            or hashlib.sha256(text.encode()).hexdigest() != digest
        ):
            raise AnalysisError("source_changed")


def resolve_inputs(
    run,
    case,
    *,
    require_current_review=True,
    cache=None,
    finding_depth=0,
    material_checked=False,
):
    if (
        run.operation == "text_topics"
        and run.parameters.get("_search_generation") == "briefs"
        and (cache is None or cache.with_content)
    ):
        from core.case_search.generation_briefs import resolve_brief

        return resolve_brief(run, case)
    cache = cache or SourceResolutionCache(case)
    if run.inputs and cache.with_content and not material_checked and not finding_depth:
        try:
            parameters = (
                run.parameters
                if run.operation
                in {"question_synthesis", "pair_authorship", SCREENSHOT_MESSAGES}
                else {}
            )
            check_operation_source_limits(case, run.operation, parameters, run.inputs)
        except ValidationError as error:
            if run._state.adding:
                raise
            raise AnalysisError(preparation_error_code(error)) from error
    digest_key = None
    if run.operation == "recording_comparison":
        digest_key = "transcript_sha256"
    elif run.operation == "source_dependence" and run.method_version != "1":
        digest_key = "extraction_sha256"
    sources = resolve_snapshots(
        run.inputs,
        case,
        run_id=run.pk,
        require_current_review=require_current_review,
        cache=cache,
        digest_key=digest_key,
    )
    if (
        cache.active_only
        and cache.check_files
        and run.operation in {"image_similarity", "sighting_group"}
    ):
        require_active_images(case, sources)
    if run.operation in references.OPERATIONS and cache.with_content:
        try:
            references.validate_selection(run.operation, sources, run.parameters)
        except ValidationError as error:
            if run._state.adding:
                raise
            raise AnalysisError(preparation_error_code(error)) from error
    if run.operation == "travel_history" and cache.with_content:
        try:
            travel.validate_selection(sources)
        except ValidationError as error:
            if run._state.adding:
                raise
            raise AnalysisError(preparation_error_code(error)) from error
    if run.operation == "email_attachments" and cache.with_content:
        try:
            attachments.selected_files(sources)
        except ValidationError as error:
            if run._state.adding:
                raise
            raise AnalysisError(preparation_error_code(error)) from error
    if run.operation == "event_notices":
        from socialmedia.event_notices import notice_capture

        for entry in run.inputs:
            if not entry.get("notice_capture") or entry[
                "notice_capture"
            ] != notice_capture(case, entry["evidence_id"]):
                raise AnalysisError("source_changed")
    if run.operation == "document_comparison" and cache.with_content:
        from document.analysis.comparison import validate_selection

        try:
            validate_selection(sources, cache.prior_results)
        except ValidationError as error:
            if run._state.adding:
                raise
            raise AnalysisError(preparation_error_code(error)) from error
    if run.operation == "bagit_receipt" and cache.with_content:
        if problem := bagit.delivery_problem(sources[0].item):
            if run._state.adding:
                raise ValidationError(problem)
            raise AnalysisError("unsupported_bagit_delivery")
    if run.operation == "content_events" and cache.with_content:
        _check_claim_extractions(case, sources, cache.prior_results)
    if run.operation == "droid_report" and cache.with_content:
        try:
            droid.selected_files(sources)
        except ValidationError as error:
            if run._state.adding:
                raise
            raise AnalysisError(preparation_error_code(error)) from error
    if run.operation in PAIR_MESSAGE_OPERATIONS and any(
        source.kind == "text-message" and source.item.recipient_id is None
        for source in sources
    ):
        raise AnalysisError("direct_messages_required")
    if run.operation == "recording_comparison":
        from audio.analysis.recordings import prepare_recordings

        prepare_recordings(sources, cache.prior_results)
    if (
        run.operation == "session_summaries"
        and "_saved_session_range" in run.parameters
    ):
        from phone.saved_summary_ranges import checked_session_range

        checked_session_range(case, run, sources)
    if run.operation in {"claim_comparison", *REVIEW_CHECKS} and any(
        source.item.is_archived for source in sources
    ):
        raise AnalysisError("source_archived")
    if run.operation in {"question_synthesis", "sighting_group", "identifier_link"}:
        validate_references(run, sources, case, cache=cache, depth=finding_depth)
        if run.operation == "identifier_link" and cache.with_content:
            from core.analysis.identifier_links import require_anchor

            require_anchor(case, run, sources)
    elif run.operation == "journey_claims":
        from geo.journey_claim_checks import check_comparison_inputs

        check_comparison_inputs(run, sources, case, cache, finding_depth)
    return sources


def require_active_images(case, sources):
    """Recheck current image rows after potentially slow storage reads."""
    expected = {
        s.item.pk: (s.item.sha256, s.item.file.name)
        for s in sources
        if s.kind == "image"
    }
    if not expected:
        return
    images = scoped_evidence(case, "image").filter(pk__in=expected, is_archived=False)
    current = {
        pk: (checksum, name)
        for pk, checksum, name in images.values_list("pk", "sha256", "file")
    }
    if current != expected:
        raise AnalysisError("source_changed")


def resolve_active_inputs(
    run, case, *, require_current_review=True, material_checked=False
):
    return resolve_inputs(
        run,
        case,
        require_current_review=require_current_review,
        cache=SourceResolutionCache(case, active_only=True),
        material_checked=material_checked,
    )


def verified_result_sources(actor_id, run, sources, data):
    """A preview wait and checksum pass can outlive access to a saved report."""
    if run.operation != "native_text":
        return sources
    from document.analysis.transactions import has_order_history, verify_order_originals

    if not has_order_history(data.get("items", ())):
        return sources
    try:
        verify_order_originals(sources, data, actor_id=actor_id)
    finally:
        # Even a failed check may lead to a case page with recovery guidance.
        case = get_case_for_verified_user(actor_id, run.case_id)
    # Recheck active IDs and checksums without a second round-trip to storage.
    return resolve_inputs(
        run,
        case,
        require_current_review=False,
        cache=SourceResolutionCache(case, active_only=True, check_files=False),
    )


def resolve_review_inputs(run, case):
    """Reference checks open the files under a shared budget, without a probe."""
    if run.operation not in REVIEW_CHECKS:
        return resolve_active_inputs(run, case, require_current_review=False)
    return resolve_inputs(
        run,
        case,
        cache=SourceResolutionCache(case, active_only=True, check_files=False),
    )


def verified_reference_sources(actor_id, run, sources):
    """Check the originals once per interactive report, outside the case lock."""
    if run.operation not in REVIEW_CHECKS:
        return sources
    try:
        REVIEW_CHECKS[run.operation](sources, actor_id=actor_id)
    finally:
        # A failed read can still return a page with recovery guidance.
        case = get_case_for_verified_user(actor_id, run.case_id)
    return resolve_review_inputs(run, case)


def resolve_processing_inputs(run, case, *, material_checked=False, cache=None):
    sighting = run.operation == "sighting_group"
    sources = resolve_inputs(
        run,
        case,
        cache=cache or SourceResolutionCache(case, active_only=True),
        require_current_review=not sighting,
        material_checked=material_checked,
    )
    if sighting:
        from core.analysis.sightings import validate_current_sighting

        validate_current_sighting(run, case, sources)
    return sources


def resolve_snapshots(
    inputs,
    case,
    *,
    run_id=None,
    require_current_review=True,
    cache=None,
    digest_key=None,
):
    """Resolve exact retained references without constructing a fictitious run."""
    sources = []
    cache = cache or SourceResolutionCache(case)
    if cache.case.pk != case.pk:
        raise AnalysisError("source_unavailable")
    try:
        cache.prepare(inputs)
    except Http404, ValueError, KeyError, ValidationError:
        raise AnalysisError("source_unavailable") from None
    original = cache.original
    prior_results = cache.prior_results
    validated_originals = cache.validated_originals

    for selected in inputs:
        try:
            item, attachment = original(selected)
            source_identifier = selected["id"]
            stored_checksum = selected["sha256"]
        except Http404, ValueError, KeyError, ValidationError:
            raise AnalysisError("source_unavailable") from None
        checksum = attachment.sha256 if attachment else item.sha256
        if checksum != stored_checksum:
            raise AnalysisError("source_changed")
        if "call_person_ids" in selected:
            participants = selected["call_person_ids"]
            if (
                selected["kind"] not in CALL_KINDS
                or not item.import_row_id
                or not isinstance(participants, list)
                or len(participants) != 2
            ):
                raise AnalysisError("source_changed")
            current = [item.sender_id, item.recipient_id]
            if any(
                pinned is not None and pinned != str(person)
                for pinned, person in zip(participants, current, strict=True)
            ):
                raise AnalysisError("source_changed")
            # A later link must not change a previously selected source's people.
            if any(
                pinned is None and person is not None
                for pinned, person in zip(participants, current, strict=True)
            ):
                item = copy(item)
                if participants[0] is None:
                    item.sender_id = None
                if participants[1] is None:
                    item.recipient_id = None
        identity = (
            selected["kind"],
            selected["evidence_id"],
            selected.get("attachment_id"),
        )
        if identity not in validated_originals:
            record = attachment or item
            if cache.check_files:
                cache.require_file(record)
            if (
                selected["kind"] == "text"
                and (
                    getattr(item, "content_sha256", None)
                    or hashlib.sha256(item.body.encode()).hexdigest()
                )
                != checksum
            ):
                raise AnalysisError("source_changed")
            if cache.with_content and (
                attachment or selected["kind"] == "text-message"
            ):
                # Quoting a passage requires the same captured message or transcript.
                # original_bytes() serializes the retained record, including its file
                # manifest when present; it does not read a recording.
                if (
                    hashlib.sha256((attachment or item).original_bytes()).hexdigest()
                    != checksum
                ):
                    raise AnalysisError("source_changed")
            validated_originals.add(identity)
        text = None
        coordinates = None
        derived_result_id = derived_run_id = None
        candidate_index = None
        segments = []
        if selected.get("result_id"):
            result_id = selected["result_id"]
            if result_id not in prior_results or (
                digest_key
                and not hasattr(prior_results[result_id], "extraction_sha256")
            ):
                try:
                    results = AnalysisResult.objects.select_related("run").defer(
                        "provenance", *(["data"] if not cache.with_content else [])
                    )
                    if digest_key:
                        results = _with_extraction_digest(results)
                    prior = results.get(
                        pk=result_id,
                        case=case,
                        run__case=case,
                        run__status__in=("complete", "partial", "empty"),
                    )
                    if prior.run.pk == run_id:
                        raise AnalysisError("invalid_source_chain")
                    # Check each retained source once per resolution, including
                    # sources not selected by this downstream run.
                    cache.prepare(prior.run.inputs)
                    for previous in prior.run.inputs:
                        old, old_attachment = original(previous)
                        if (
                            old_attachment.sha256 if old_attachment else old.sha256
                        ) != previous["sha256"]:
                            raise AnalysisError("source_changed")
                except (
                    AnalysisResult.DoesNotExist,
                    Http404,
                    ValueError,
                    KeyError,
                    ValidationError,
                ):
                    raise AnalysisError("source_unavailable") from None
                prior_results[result_id] = prior
            prior = prior_results[result_id]
            if digest_key and (
                not prior.extraction_sha256
                or prior.extraction_sha256 != selected.get(digest_key)
            ):
                raise AnalysisError("source_changed")
            if prior.run.pk == run_id:
                raise AnalysisError("invalid_source_chain")
            matching = {
                x["id"]
                for x in prior.run.inputs
                if x.get("kind") == selected["kind"]
                and x.get("evidence_id") == str(item.pk)
                and x.get("sha256") == checksum
                and x.get("attachment_id") == selected.get("attachment_id")
            }
            if not matching:
                raise AnalysisError("source_changed")
            pieces = []
            cursor = 0
            for index, piece in enumerate(
                prior.data.get("items", []) if cache.with_content else []
            ):
                if not matching.intersection(piece.get("source_ids", [])):
                    continue
                value = piece.get("text", "")
                if pieces:
                    cursor += 1  # Exact separator in the retained derived text view.
                segments.append(
                    {
                        "start": cursor,
                        "end": cursor + len(value),
                        "finding_index": index,
                        "anchors": piece.get("anchors", []),
                    }
                )
                cursor += len(value)
                pieces.append(piece)
            text = "\n".join(x.get("text", "") for x in pieces)
            derived_result_id, derived_run_id = str(prior.pk), str(prior.run_id)
            if prior.run.operation == "geocode_locations":
                candidate_index = selected.get("geocode_candidate")
                candidates = [
                    (index, x)
                    for index, x in enumerate(prior.data.get("items", []))
                    if matching.intersection(x.get("source_ids", []))
                    and x.get("values", {}).get("latitude") is not None
                ]
                if isinstance(candidate_index, bool):
                    raise AnalysisError("ambiguous_geocode")
                if candidate_index is None and len(candidates) == 1:
                    candidate_index = candidates[0][0]
                candidates = [x for index, x in candidates if index == candidate_index]
                if len(candidates) != 1:
                    raise AnalysisError("ambiguous_geocode")
                reviews = prior.reviews.filter(case=case, item_index=candidate_index)
                if not require_current_review:
                    reviews = reviews.filter(pk=selected.get("review_id"))
                review = reviews.first()
                if not review or review.decision != "accepted":
                    raise AnalysisError("geocode_review_required")
                values = candidates[0]["values"]
                coordinates = (float(values["latitude"]), float(values["longitude"]))
        sources.append(
            Source(
                source_identifier,
                selected["kind"],
                item,
                attachment,
                text,
                coordinates,
                derived_result_id,
                derived_run_id,
                tuple(segments),
                geocode_candidate=candidate_index,
            )
        )
    return sources
