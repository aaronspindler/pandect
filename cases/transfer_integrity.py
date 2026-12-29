"""Check the meaning and consistency of retained records before publication."""

import hashlib
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.core.exceptions import ValidationError

from core.analysis.errors import AnalysisError
from core.analysis.result_validation import validate_output
from core.models import ChatTurn, FileEvidence
from core.parser_contract import valid_region
from geo.vehicle_imports import MAX_GROUPS
from phone.instagram_parser import (
    PARSER_VERSION,
    InstagramImportError,
    instagram_page_path,
)
from phone.models import CallHistoryRow, CallPersonLink
from socialmedia.captures import validate_public_url

from .transfer_counts import check_count
from .transfer_records import (
    CALL_EVIDENCE,
    EVIDENCE,
    HASH,
    INSTAGRAM_SOURCE,
    INSTAGRAM_THREAD,
    MESSAGE_ATTACHMENT,
    MESSAGE_GROUP,
    MESSAGE_MEMBERSHIP,
    PAIR,
    SHERLOCK_SCAN,
    TEXT_MESSAGE,
    WRITTEN_ATTRIBUTION,
    GraphError,
    historical_fields,
    record_uuid,
)
from .transfer_references import typed_kind


def _run_sources(run):
    if not hasattr(run, "_transfer_sources"):
        run._transfer_sources = {item["id"]: item for item in run.inputs}
    return run._transfer_sources


def _call_party_key(row_id, role):
    return b"c" + row_id.bytes + role.encode("ascii")


def _group_source_key(message_id, document_id):
    return b"m" + message_id.bytes + document_id.bytes


def _check_message_matches(instances, relationships):
    for member in instances[MESSAGE_MEMBERSHIP].values():
        group, message = member.group, member.message
        is_anchor = message.pk == group.anchor_id
        is_export = b"export-message" + message.pk.bytes in relationships
        is_screenshot = b"screenshot-message" + message.pk.bytes in relationships
        if (
            message.case_id != group.case_id
            or message.sender_id != group.sender_id
            or message.recipient_id != group.recipient_id
            or (member.removed_at is None and member.removed_by_id is not None)
            or (is_anchor and (not member.is_anchor_copy or member.removed_at))
            or (member.is_anchor_copy and member.removed_at is not None)
            or (
                member.is_anchor_copy
                and not is_anchor
                and (
                    not is_export
                    or (group.anchor_id and message.sha256 != group.anchor.sha256)
                )
            )
            or (is_anchor and not (is_export or is_screenshot))
            or (not member.is_anchor_copy and not is_screenshot)
        ):
            raise GraphError("Invalid conversation match membership.")
        relationships.setdefault(b"matched-group" + group.pk.bytes, b"")
        if member.removed_at is None:
            key = b"active-match" + message.pk.bytes
            if key in relationships:
                raise GraphError("A message is active in more than one match.")
            relationships.setdefault(key, b"")
        if is_anchor:
            relationships.setdefault(b"match-anchor" + group.pk.bytes, b"")

    for group in instances[MESSAGE_GROUP].values():
        if (
            group.sender_id == group.recipient_id
            or group.sender.case_id != group.case_id
            or group.recipient.case_id != group.case_id
            or b"matched-group" + group.pk.bytes not in relationships
            or (
                group.anchor_id
                and b"match-anchor" + group.pk.bytes not in relationships
            )
        ):
            raise GraphError("Invalid conversation match anchor.")


def check_relationships(instances, relationships):
    for item in instances["cases.case"].values():
        if item.reporting_timezone:
            try:
                ZoneInfo(item.reporting_timezone)
            except ValueError, ZoneInfoNotFoundError:
                raise GraphError("Unknown conversation reporting time zone.") from None

    if any(
        pair.first_person_id > pair.second_person_id
        for pair in instances[PAIR].values()
    ):
        raise GraphError("A conversation pair is out of order.")

    # Accumulate source keys before checking the records that depend on them.
    _check_instagram_pages(instances, relationships)
    _check_export_contexts(instances, relationships)
    _check_originals(instances, relationships)
    _check_message_sources(instances, relationships)
    _check_vehicle_locations(instances)
    _check_saved_chats(instances)
    _check_saved_analysis(instances)
    _check_time_comparisons(instances, relationships)


def _check_time_comparisons(instances, relationships):
    """Validate the same statement pages and current trip the reader requires."""
    from core.evidence.time_comparison import digest
    from document.analysis.presentation import transaction_rows

    documents = instances["document.documentevidence"]
    pending = 0
    last_result_id, lines = None, None
    for comparison in instances["core.timecomparison"].values():
        try:
            # Keep at most one rebuilt extraction, even for a large package.
            if last_result_id != comparison.result_id:
                lines = transaction_rows(comparison.result)
                last_result_id = comparison.result_id
            comparison.checked_readings(verified_rows=lines)
        except (
            ValidationError,
            AttributeError,
            KeyError,
            IndexError,
            ValueError,
            TypeError,
        ):
            raise GraphError(
                "Invalid recorded time comparison in case package."
            ) from None
        trip = comparison.member.trip
        generation = trip.generation
        if (
            generation.state.current_generation_id == generation.pk
            and generation.state.revision == generation.revision
        ):
            relationships.setdefault(b"compared-trip" + trip.pk.bytes, b"")

        checked = b"compared-result" + comparison.result_id.bytes
        if checked in relationships:
            continue
        relationships[checked] = b""
        for source in comparison.result.run.inputs:
            if source.get("kind") != "document":
                raise GraphError("Invalid source for a statement comparison.")
            document_id = record_uuid(source.get("evidence_id"))
            if document_id in documents and documents[document_id].sha256 != source.get(
                "sha256"
            ):
                raise GraphError("The comparison cites another statement version.")
        for row in lines.values():
            if record_uuid(row["document_id"]) not in documents:  # Unavailable history.
                continue
            index = row["index"]
            key = b"statement-page" + comparison.result_id.bytes + index.to_bytes(4)
            if key not in relationships:
                anchors = comparison.result.data["items"][index]["anchors"]
                relationships[key] = digest(
                    [row["document_id"], row["sha256"], anchors]
                ).encode()
                pending += 1
    if last_result_id is not None:
        _check_compared_trips(instances, relationships)
    if not pending:
        return
    for passage in instances["core.extractedpassage"].values():
        key = (
            b"statement-page" + passage.result_id.bytes + passage.item_index.to_bytes(4)
        )
        if (required := relationships.pop(key, None)) is not None:
            if (
                passage.kind != "document"
                or passage.attachment_id
                or required
                != digest(
                    [str(passage.evidence_id), passage.evidence_sha256, passage.anchors]
                ).encode()
            ):
                raise GraphError("The comparison cites a changed statement page.")
            relationships[key] = b""  # A second passage for this page is ambiguous.
            pending -= 1
    if pending:
        raise GraphError("A statement page cited by the comparison is missing.")


def _check_compared_trips(instances, relationships):
    """Keep at most one citation's worth of membership IDs per referenced trip."""
    from geo.trip_citations import MAX_OBSERVATIONS, verified_inputs

    members = instances["geo.vehicletripsource"]
    for member in members.values():
        key = b"compared-trip" + member.trip_id.bytes
        ids = relationships.pop(key, None)
        if ids is None:
            continue
        if ids.count(b" ") >= MAX_OBSERVATIONS:
            raise GraphError("Too many observations in a compared trip.")
        relationships[key] = ids + str(member.pk).encode() + b" "
    for trip in instances["geo.vehicletrip"].values():
        ids = relationships.pop(b"compared-trip" + trip.pk.bytes, None)
        if ids is None:
            continue
        ordered = sorted(
            (members[record_uuid(identifier.decode())] for identifier in ids.split()),
            key=lambda member: member.ordinal,
        )
        if not verified_inputs(trip, ordered):
            raise GraphError("A compared trip no longer matches its observations.")


def _check_instagram_pages(instances, relationships):
    for source in instances[INSTAGRAM_SOURCE].values():
        try:
            path = instagram_page_path(source.path)
            source.clean()
        except InstagramImportError, ValidationError:
            raise GraphError("Invalid retained Instagram source page.") from None
        key = b"instagram-source" + source.document_id.bytes
        if (
            path.rsplit("/", 1)[-1] != f"message_{source.page_number}.json"
            or key in relationships
        ):
            raise GraphError("Invalid retained Instagram source page.")
        relationships[key] = b""
        relationships.setdefault(b"instagram-thread" + source.thread_id.bytes, b"")
    for thread in instances[INSTAGRAM_THREAD].values():
        if b"instagram-thread" + thread.pk.bytes not in relationships:
            raise GraphError("The Instagram conversation's source pages are missing.")


def _check_export_contexts(instances, relationships):
    has_message_matches = bool(instances[MESSAGE_GROUP])
    for item in instances["phone.communicationcontext"].values():
        if item.source_sha256 != item.source_document.sha256:
            raise GraphError(
                "Message provenance no longer matches the original export."
            )
        if item.parser_version == PARSER_VERSION and (
            b"instagram-source" + item.source_document_id.bytes not in relationships
            or not isinstance(item.source_context, dict)
            or item.source_context.get("json_pointer")
            != f"/messages/{item.source_row - 1}"
        ):
            raise GraphError("An Instagram message's exact source is missing.")
        relationships.setdefault(
            _group_source_key(item.message_id, item.source_document_id), b""
        )
        if has_message_matches:
            relationships.setdefault(b"export-message" + item.message_id.bytes, b"")


def _check_message_original(item, relationships):
    if (item.recipient_id is None) == (item.group_source_id is None):
        raise GraphError("A message has an invalid destination.")
    has_recording = item.voice_note_id is not None
    originals = (
        bool(item.body),
        item.image_source_anchor is not None,
        has_recording,
    )
    if sum(originals) != 1 or (has_recording and item.recipient_id is None):
        raise GraphError("A message has invalid original material.")
    if has_recording:
        key = b"v" + item.voice_note_id.bytes
        if key in relationships:
            raise GraphError("Voice notes use the same original recording.")
        relationships[key] = b""
    if (
        item.group_source_id
        and _group_source_key(item.pk, item.group_source_id) not in relationships
    ):
        raise GraphError("The group message's original source is missing.")


def _check_originals(instances, relationships):
    for label in EVIDENCE | {"phone.callevidenceattachment"}:
        for item in instances[label].values():
            if HASH.fullmatch(item.sha256) is None:
                raise GraphError("Invalid original SHA-256.")
            if isinstance(item, FileEvidence):
                continue
            if label == TEXT_MESSAGE:
                _check_message_original(item, relationships)
            if label in CALL_EVIDENCE:
                _check_call(item, relationships)
            if label == "phone.callevidenceattachment" and (
                (item.phone_call_id is None) == (item.facetime_id is None)
                or not (item.transcript or item.file)
                or item.call.sender_id is None
                or item.call.recipient_id is None
                or (
                    not item.file
                    and (item.original_filename or item.audio_sha256 or item.byte_size)
                )
            ):
                raise GraphError("A call addition has invalid original material.")
            if label == "text.textevidence" and not item.body:
                raise GraphError("A retained text original is empty.")
            if label.startswith("geo.") and (
                (item.latitude is None) != (item.longitude is None)
                or (item.latitude is None and not item.address.strip())
                or (item.latitude is not None and not -90 <= item.latitude <= 90)
                or (item.longitude is not None and not -180 <= item.longitude <= 180)
            ):
                raise GraphError("Invalid location original in case package.")
            content = (
                item.body.encode("utf-8")
                if label == "text.textevidence"
                else item.original_bytes()
            )
            if hashlib.sha256(content).hexdigest() != item.sha256:
                raise GraphError("A retained original no longer matches its checksum.")

    for review in instances["text.eventdatereview"].values():
        try:
            review.clean()
            for key, result in (
                ("claim", review.result),
                ("clock", review.result),
                ("correction", review.reference_result),
                ("correction_clock", review.reference_result),
            ):
                citation = review.snapshot.get(key)
                if citation and "quote" in citation:
                    _check_date_quote(instances, result.run, citation)
        except ValidationError, KeyError, TypeError, AttributeError:
            raise GraphError("Invalid event date review in case package.") from None

    for row in instances[WRITTEN_ATTRIBUTION].values():
        _check_written_attribution(row, instances)

    for link in instances["phone.callpersonlink"].values():
        if (
            relationships.pop(_call_party_key(link.row_id, link.role), None)
            != link.person_id.bytes
        ):
            raise GraphError("A call party link does not match its retained call.")

    for row in instances["phone.callhistoryimport"].values():
        if row.status != "completed" or row.source_sha256 != row.document.sha256:
            raise GraphError("Call import provenance no longer matches the original.")


def _check_date_quote(instances, run, citation):
    """Compare the entire quote with its retained text, including any local time."""
    anchor = citation["anchor"]
    if version := anchor.get("derived_result_id"):
        results = instances["core.analysisresult"]
        key = record_uuid(version)
        if key not in results:  # Already listed as unavailable in this package.
            return
        anchor = anchor["extraction_ranges"][0]
        index = anchor["finding_index"]
        items = results[key].data["items"]
        if (
            type(index) is not int
            or not 0 <= index < len(items)
            or anchor["original_anchors"] != items[index]["anchors"]
        ):
            raise ValidationError("The quoted date passage does not match.")
        text = items[index]["text"]
    else:
        source = _run_sources(run)[anchor["source_id"]]
        if attachment := source.get("attachment_id"):
            originals = instances["phone.callevidenceattachment"]
            key = record_uuid(attachment)
        else:
            originals = instances[typed_kind(source["kind"])]
            key = record_uuid(source.get("evidence_id", source["id"]))
        if key not in originals:
            return
        original = originals[key]
        if original.sha256 != source["sha256"]:
            raise ValidationError("The quoted date source does not match.")
        text = original.transcript if attachment else original.body
    if text[anchor["start"] : anchor["end"]] != citation["quote"]:
        raise ValidationError("The quoted date text does not match.")


def _check_message_sources(instances, relationships):
    has_message_matches = bool(instances[MESSAGE_GROUP])
    for row in instances[MESSAGE_ATTACHMENT].values():
        try:
            row.clean()
        except ValidationError:
            raise GraphError("An imported message has an invalid attachment.") from None
    for row in instances["phone.screenshotmessagesource"].values():
        if row.source_sha256 != row.image.sha256 or not valid_region(row.region):
            raise GraphError("Screenshot provenance no longer matches the original.")
        if has_message_matches:
            relationships.setdefault(b"screenshot-region" + row.message_id.bytes, b"")
    for row in instances["phone.screenshotmessagecontext"].values():
        try:
            row.validate_provenance()
        except ValidationError:
            raise GraphError("A screenshot message has invalid provenance.") from None
        if row.time_source_id is not None:
            sources = instances[typed_kind(row.time_source_kind)]
            if (
                row.time_source_id in sources
                and sources[row.time_source_id].sha256 != row.time_source_sha256
            ):
                raise GraphError("A screenshot sent-time source checksum differs.")
        if b"screenshot-region" + row.message_id.bytes in relationships:
            relationships.setdefault(b"screenshot-message" + row.message_id.bytes, b"")
    _check_message_matches(instances, relationships)
    for row in instances["phone.screenshotimportreview"].values():
        if (
            not row.state.get("published")
            or historical_fields("phone.screenshotimportreview", {"state": row.state})[
                "state"
            ]
            != row.state
        ):
            raise GraphError("Invalid published screenshot decisions in case package.")


def _check_vehicle_locations(instances):
    for row in instances["geo.vehiclelocationimport"].values():
        if (
            row.status != "complete"
            or not row.completed_at
            or row.document.uploaded_by_id != row.uploaded_by_id
            or len(row.groups) > MAX_GROUPS
            or len(row.vehicle_mapping) != len(row.groups)
            or any(
                row.assigned_vehicle_id(index) is None
                for index in range(len(row.groups))
            )
        ):
            raise GraphError("Invalid retained vehicle import.")
    for review in instances["geo.deviceassociationreview"].values():
        try:
            review.clean()
            if not review.decision or any(
                row.confirmed_vehicle_id() not in instances["vehicle.vehicle"]
                for row in (review.first_row, review.second_row)
            ):
                raise GraphError("Missing device decision or case vehicle.")
        except ValidationError:
            raise GraphError("Invalid retained device association review.") from None
    for row in instances["geo.vehiclelocationgpslink"].values():
        observation = row.observation
        if (
            row.source_row < 2
            or not -1440 <= row.observation_time_offset_minutes <= 1440
            or row.observation_sha256 != observation.sha256
            or observation.latitude is not None
            or not observation.import_batch_id
            or row.document_id == observation.import_batch.document_id
        ):
            raise GraphError("Invalid retained miTrail GPS source link.")
        try:
            ZoneInfo(row.timezone)
        except ValueError, ZoneInfoNotFoundError:
            raise GraphError("Unknown miTrail GPS export time zone.") from None
    for row in instances["geo.vehicletripstate"].values():
        if row.current_generation_id and (
            row.current_generation.state_id != row.pk
            or row.current_generation.vehicle_id != row.vehicle_id
        ):
            raise GraphError("Invalid current vehicle trip generation.")
    for row in instances["geo.vehicletripgeneration"].values():
        if (
            row.vehicle_id != row.state.vehicle_id
            or row.status in {"queued", "running"}
            or row.geocode_status in {"queued", "running", "pending"}
        ):
            raise GraphError("Invalid retained trip generation.")
    for row in instances["geo.vehicletrip"].values():
        if row.vehicle_id != row.generation.vehicle_id:
            raise GraphError("A trip does not match its vehicle generation.")
    for row in instances["geo.vehicletripsource"].values():
        if row.trip.generation_id != row.input.generation_id:
            raise GraphError("A trip source does not match its vehicle generation.")


def _check_search_target(source, instances):
    """Check the additional link behind each retained account, note or review."""
    locator = source.locator
    surface = locator.get("surface")
    if surface == "record" and locator.get("record_surface") == "social":
        accounts = instances["socialmedia.socialaccount"]
        pk = record_uuid(locator["pk"])
        if pk in accounts and accounts[pk].person_id != source.evidence_id:
            raise GraphError("A saved account belongs to a different person.")
    if surface in ("case", "record") and (
        source.result_id or locator.get("chat_turn_id") or locator.get("dependencies")
    ):
        raise GraphError("A saved record has unrelated source links.")
    if surface not in ("review", "note"):
        return
    targets = instances[
        "core.analysisreview" if surface == "review" else "core.importantnote"
    ]
    pk = record_uuid(locator["pk"])
    if pk not in targets:
        # An explicitly unavailable historical citation has no surviving target.
        return
    target = targets[pk]
    deps = []
    turn_id = None
    if surface == "review":
        result_id, index = target.result_id, target.item_index
    else:
        item = target.item
        result_id, index = item.finding_result_id, item.item_index
        if item.chat_turn_id:
            if item.chat_turn_id == source.turn_id:
                raise GraphError("A saved reply cites a note on itself.")
            turn_id = str(item.chat_turn_id)
        if item.evidence_id:
            deps = [{"kind": item.evidence_kind, "id": str(item.evidence_id)}]
    if (
        source.result_id != result_id
        or type(locator.get("item_index")) is not type(index)
        or locator.get("item_index") != index
        or locator.get("chat_turn_id") != turn_id
        or locator.get("dependencies") != deps
    ):
        raise GraphError("A saved annotation cites a different target.")


def _check_saved_chats(instances):
    for row in instances["core.chatsource"].values():
        _check_search_target(row, instances)
    for row in instances["core.chatmatch"].values():
        if row.turn_id != row.source.turn_id or row.end != row.start + len(row.quote):
            raise GraphError("Invalid saved chat match.")
    for row in instances["core.chatanalysisproposal"].values():
        if row.status == "offered" or (
            row.continuation_id and row.continuation.chat_id != row.parent.chat_id
        ):
            raise GraphError("A saved proposal has an invalid continuation.")
    for row in instances["core.chatturn"].values():
        _check_reply(row.answer)
        if (
            row.status in {"queued", "running"}
            or len(row.question) > ChatTurn._meta.get_field("question").max_length
            or (row.review_of_id and row.review_of.chat_id != row.chat_id)
            or historical_fields(
                "core.chatturn",
                {
                    "execution": row.execution,
                    "plan": row.plan,
                },
            )
            != {"execution": row.execution, "plan": row.plan}
        ):
            raise GraphError("Invalid saved chat state in case package.")
        check_count(row)


def _check_saved_analysis(instances):
    for row in instances["core.analysisrun"].values():
        if (
            row.status in {"queued", "running"}
            or historical_fields(
                "core.analysisrun",
                {
                    "parameters": row.parameters,
                },
            )["parameters"]
            != row.parameters
        ):
            raise GraphError("Invalid saved analysis state in case package.")
    for row in instances["core.analysisresult"].values():
        if (
            historical_fields("core.analysisresult", {"provenance": row.provenance})[
                "provenance"
            ]
            != row.provenance
        ):
            raise GraphError("Invalid saved analysis provenance in case package.")
        # Some historical results omitted an empty summary. The owning result
        # validator checks item shapes, source keys and bounded anchor types.
        lengths = dict.fromkeys(_run_sources(row.run), 2**31 - 1)
        try:
            validate_output({"summary": "", **row.data}, (), source_lengths=lengths)
        except AnalysisError, TypeError, KeyError:
            raise GraphError("Invalid saved analysis result in case package.") from None
    for row in instances["core.analysisfinding"].values():
        if row.item_index >= len(row.result.data.get("items", ())):
            raise GraphError("A saved finding is missing its result item.")
    for row in instances["core.analysisfindingsource"].values():
        finding = row.finding
        result = finding.result
        item = result.data["items"][finding.item_index]
        original = _run_sources(result.run).get(str(row.source_id))
        if (
            original is None
            or str(row.source_id) not in item.get("source_ids", ())
            or original["kind"] != row.kind
            or original.get("evidence_id", original["id"]) != str(row.evidence_id)
            or original.get("attachment_id")
            != (str(row.attachment_id) if row.attachment_id else None)
            or original.get("sha256") != row.source_sha256
        ):
            raise GraphError("A saved finding has contradictory source information.")
    for row in instances["core.caseanalysisbatch"].values():
        if (
            row.status == "queued"
            or historical_fields("core.caseanalysisbatch", {"scope": row.scope})[
                "scope"
            ]
            != row.scope
        ):
            raise GraphError("Invalid saved analysis batch state in case package.")


def _check_written_attribution(row, instances):
    if (row.text_evidence_id is None) == (row.passage_id is None):
        raise GraphError("A written attribution needs one retained source.")
    if row.text_evidence_id is not None:
        version = row.text_evidence.sha256
        texts = [row.text_evidence.body]
    else:
        from text.analysis.written_communication import _email_body

        passage = row.passage
        if (
            passage.kind not in {"document", "image"}
            or passage.result.run.operation not in {"native_text", "ocr"}
            or passage.attachment_id is not None
        ):
            raise GraphError("A written attribution has an unsupported passage.")
        version = hashlib.sha256(passage.text.encode()).hexdigest()
        texts = [passage.text]
        originals = instances[typed_kind(passage.kind)]
        if passage.evidence_id in originals:
            original = originals[passage.evidence_id]
            if original.sha256 != passage.evidence_sha256:
                raise GraphError("A written passage no longer matches its original.")
            if (
                passage.kind == "document"
                and passage.result.run.operation == "native_text"
                and original.original_filename.lower().endswith(".eml")
            ):
                texts = [_email_body(passage.text, {})[0]]
        elif (
            passage.kind == "document" and passage.result.run.operation == "native_text"
        ):
            # A historical extraction may have lost its original and its filename.
            texts.append(_email_body(passage.text, {})[0])
    if row.source_sha256 != version or not any(
        0 <= row.start < row.end <= len(body)
        and body[row.start : row.end].strip()
        and row.text_sha256
        == hashlib.sha256(body[row.start : row.end].encode()).hexdigest()
        for body in texts
    ):
        raise GraphError("A written attribution no longer matches its retained source.")


def _check_call(item, calls):
    if not item.import_row_id:
        if item.sender_id is None or item.recipient_id is None:
            raise GraphError("A call is missing a participant.")
        return
    row = item.import_row
    if (
        row.disposition != CallHistoryRow.Disposition.PUBLISHED
        or row.issue
        or row.kind != item.communication_kind
        or row.occurred_at is None
        or row.occurred_at != item.occurred_at
        or row.duration != item.duration
        or row.batch.source_sha256 != row.batch.document.sha256
    ):
        raise GraphError("A call does not match its source row.")
    if row.pk.bytes in calls:
        raise GraphError("More than one call references the same source row.")
    calls[row.pk.bytes] = b""
    for role in CallPersonLink.Role:
        person_id = getattr(item, f"{role}_id")
        if person_id is not None:
            calls[_call_party_key(row.pk, role)] = person_id.bytes


def _check_reply(answer):
    claims = answer.get("claims", [])
    if type(claims) is not list:
        raise GraphError("Invalid saved reply claims.")
    for claim in claims:
        if (
            type(claim) is not dict
            or type(claim.get("text")) is not str
            or type(claim.get("citations")) is not list
        ):
            raise GraphError("Invalid saved reply claim.")
        for citation in claim["citations"]:
            _check_citation(citation)
    related = answer.get("related", [])
    if type(related) is not list or len(related) > 3:
        raise GraphError("Invalid related passages in saved reply.")
    for citation in related:
        _check_citation(citation)
        if not citation["quote"].strip() or len(citation["quote"]) > 240:
            raise GraphError("Invalid related passage in saved reply.")


def _check_citation(citation):
    if (
        type(citation) is not dict
        or type(citation.get("key")) is not str
        or type(citation.get("quote")) is not str
        or type(citation.get("start")) is not int
        or type(citation.get("end")) is not int
        or not 0 <= citation["start"] <= citation["end"]
        or citation["end"] - citation["start"] != len(citation["quote"])
    ):
        raise GraphError("Invalid saved reply citation.")


def check_sherlock(instances, reviewed_results):
    for scan in instances[SHERLOCK_SCAN].values():
        if scan.status not in {"complete", "failed"}:
            raise GraphError("A case package contains unfinished Sherlock work.")
    for capture in instances["socialmedia.publiccapture"].values():
        try:
            validate_public_url(capture.source_url)
        except ValidationError:
            raise GraphError("A public capture has an invalid URL.") from None
        if (
            sum(
                bool(pk)
                for pk in (capture.text_id, capture.image_id, capture.document_id)
            )
            != 1
            or capture.hit_id
            and (capture.hit.status != "found" or not capture.hit.candidate_id)
        ):
            raise GraphError("A public capture has an invalid source or profile.")
    for candidate in instances["socialmedia.sherlockcandidate"].values():
        if candidate.social_account_id and (
            candidate.social_account.person_id != candidate.person_id
        ):
            raise GraphError("A Sherlock account is attached to a different person.")
    for review in instances["socialmedia.sherlockreview"].values():
        if (
            review.scan.status != "complete"
            or review.candidate.person_id != review.scan.person_id
        ):
            raise GraphError("A Sherlock review references a different profile.")
        reviewed_results.setdefault(
            review.scan_id.bytes + review.candidate_id.bytes, b""
        )
        if review.evidence_id:
            sources = instances[typed_kind(review.evidence_kind)]
            if not HASH.fullmatch(review.evidence_sha256) or (
                review.evidence_id in sources
                and review.evidence_sha256 != sources[review.evidence_id].sha256
            ):
                raise GraphError("A Sherlock citation has an invalid source checksum.")
    for row in instances["socialmedia.sherlocksiteresult"].values():
        if row.scan.status != "complete" or (
            row.candidate_id
            and (
                row.candidate.person_id != row.scan.person_id
                or row.candidate.site != row.site
            )
        ):
            raise GraphError("A Sherlock result references a different profile.")
        if row.status == "found" and row.candidate_id:
            reviewed_results.pop(row.scan_id.bytes + row.candidate_id.bytes, None)
    if reviewed_results:
        raise GraphError("A Sherlock review has no matching scan result.")
