"""Identify typed source references without crossing case boundaries."""

import re
from collections import defaultdict
from itertools import batched

from django.core.exceptions import ValidationError

from core.evidence.types import KINDS

from .transfer_archive import MAX_MANIFEST, TransferError
from .transfer_large_records import DiskRecords
from .transfer_records import (
    BATCH,
    HASH,
    PAIR,
    WRITTEN_ATTRIBUTION,
    GraphError,
    case_records,
    record_ids,
    record_model,
    record_uuid,
)

ANNOTATIONS = {
    "case": "cases.case",
    "note": "core.importantnote",
    "review": "core.analysisreview",
}
RECORDS = {
    "person": "people.person",
    "vehicle": "vehicle.vehicle",
    "poi": "geo.pointofinterest",
}


def typed_kind(kind):
    if type(kind) is not str or kind not in KINDS:
        raise GraphError("A case package contains an unsupported evidence reference.")
    return KINDS[kind]._meta.label_lower


def _brief_references(revision):
    from .briefs import MAX_EXHIBITS, BriefExhibitForm, BriefForm

    form = BriefForm(revision)
    if not form.is_valid() or any(
        form.cleaned_data[key] != revision[key]
        for key in ("title", "conclusion", "questions")
    ):
        raise GraphError("Invalid case brief text.")
    exhibits = revision.get("exhibits")
    if (
        not isinstance(exhibits, list)
        or not 1 <= len(exhibits) <= MAX_EXHIBITS
        or (revision.get("reviewed_at") is None)
        != (revision.get("reviewed_by_id") is None)
    ):
        raise GraphError("Invalid case brief review.")
    seen = set()
    for row in exhibits:
        if (
            type(row) is not dict
            or set(row)
            != set(BriefExhibitForm.base_fields) | {"ref", "version", "context_hash"}
            or type(row["include_checksum"]) is not bool
            or any(
                type(v) is not str for k, v in row.items() if k != "include_checksum"
            )
            or not re.fullmatch("[0-9a-f]{64}", row["version"])
            or row["ref"] in seen
        ):
            raise GraphError("Invalid case brief exhibit.")
        form = BriefExhibitForm(row, source={"ref": row["ref"], "checksum": True})
        digest = row["context_hash"]
        if (
            not form.is_valid()
            or (bool(digest) != (row["wording"] != "paraphrase"))
            or (digest and not re.fullmatch("[0-9a-f]{64}", digest))
            or form.snapshot(row["ref"], row["version"], digest) != row
        ):
            raise GraphError("Invalid case brief disclosure.")
        seen.add(row["ref"])
        kind, _, identifier = row["ref"].partition(":")
        yield typed_kind(kind), identifier


def _written_references(source):
    writing = source["written"]
    if type(writing) is not dict or type(writing.get("explicit")) is not bool:
        raise GraphError("A saved written comparison has an invalid attribution.")
    kind = writing.get("kind")
    identifier = writing.get("source_id")
    record_uuid(identifier)
    if kind == "text" and source["kind"] == "text":
        if identifier != source.get("evidence_id"):
            raise GraphError("A saved writing span points to a different original.")
    elif kind == "passage" and source["kind"] in {"document", "image"}:
        yield "core.extractedpassage", identifier
    else:
        raise GraphError("A saved written comparison has an unsupported source.")
    if writing.get("person_id") is not None:
        yield "people.person", writing["person_id"]
    if writing["explicit"]:
        yield WRITTEN_ATTRIBUTION, writing.get("attribution_id")


def _snapshot_references(source):
    yield typed_kind(source["kind"]), source.get("evidence_id", source.get("id"))
    for field, model in (
        ("attachment_id", "phone.callevidenceattachment"),
        ("result_id", "core.analysisresult"),
        ("review_id", "core.analysisreview"),
    ):
        if source.get(field):
            yield model, source[field]
    if "written" in source:
        yield from _written_references(source)
    if "call_person_ids" in source:
        parties = source["call_person_ids"]
        if type(parties) is not list or len(parties) != 2:
            raise GraphError("A saved analysis has invalid call participants.")
        for person in parties:
            if person is not None:
                yield "people.person", person


def _follow_up_references(refs, *, opening):
    from core.evidence.packet import MAX_EXHIBITS

    if type(refs) is not dict or (opening and not refs) or len(refs) > MAX_EXHIBITS:
        raise GraphError("Invalid follow-up scope.")
    if opening and refs.keys() == {"result_id", "item_index"}:
        yield from _working_set_references([refs])
        return
    for ref, version in refs.items():
        if not isinstance(version, str) or not HASH.fullmatch(version):
            raise GraphError("Invalid follow-up source version.")
        kind, _, key = ref.partition(":")
        yield typed_kind(kind), key


def _typed_references(rows):
    for task in rows.get("cases.followup", ()):
        yield from _follow_up_references(task["sources"], opening=True)
    for change in rows.get("cases.followupchange", ()):
        yield from _follow_up_references(change["sources"], opening=False)
    for revision in rows.get("cases.briefrevision", ()):
        yield from _brief_references(revision)
    for label, kind_field, id_field in (
        ("core.analysisfindingsource", "kind", "evidence_id"),
        ("core.extractedpassage", "kind", "evidence_id"),
        ("core.chatselectionmember", "kind", "evidence_id"),
        ("core.importantitem", "evidence_kind", "evidence_id"),
        ("phone.screenshotmessagecontext", "time_source_kind", "time_source_id"),
        ("socialmedia.sherlockreview", "evidence_kind", "evidence_id"),
    ):
        for row in rows.get(label, ()):
            if row[id_field] is not None:
                yield typed_kind(row[kind_field]), row[id_field]
    for label in ("core.analysisfindingsource", "core.extractedpassage"):
        for row in rows.get(label, ()):
            if row["attachment_id"]:
                yield "phone.callevidenceattachment", row["attachment_id"]
    for row in rows.get("core.chatsource", ()):
        locator = row["locator"]
        if type(locator) is not dict:
            raise GraphError("A saved source locator is invalid.")
        surface = locator.get("surface")
        if surface == "trip":
            if (
                row["evidence_kind"] != "possible-trip"
                or row["evidence_kind"] != locator.get("kind")
                or row["evidence_id"] != locator.get("pk")
            ):
                raise GraphError("A saved chat source does not match its trip locator.")
        elif (
            surface in ("record", *ANNOTATIONS)
            or row["evidence_kind"] in RECORDS
            or row["evidence_kind"] in ANNOTATIONS
        ):
            kind, pk = row["evidence_kind"], locator.get("pk")
            key = f"{surface}:{kind}:{pk}"
            record_key = f"{kind}:{row['evidence_id'] or pk}"
            if (
                surface != ("record" if kind in RECORDS else kind)
                or locator.get("kind") != kind
                or locator.get("evidence_id") != row["evidence_id"]
                or locator.get("result_id") != row["result_id"]
                or not row["key"] == locator.get("key") == key
                or not row["record_key"] == locator.get("record_key") == record_key
            ):
                raise GraphError(
                    "A saved chat source does not match its search locator."
                )
        elif row["evidence_id"] is not None:
            yield typed_kind(row["evidence_kind"]), row["evidence_id"]
        if row["result_id"]:
            yield "core.analysisresult", row["result_id"]
        yield from _locator_references(locator, row["case_id"])
    for row in rows.get("core.narrativerelationship", ()):
        yield from _locator_references(row["locator"], row["case_id"])

    for row in rows.get("core.analysisrun", ()):
        parameters = row["parameters"]
        if preview := parameters.get("preview_run_id"):
            yield "core.analysisrun", preview
        if (
            row["operation"] == "imessage_import"
            and parameters.get("phase") == "import"
        ):
            people = parameters.get("people", {})
            if type(people) is not dict:
                raise GraphError("A saved import has invalid participant links.")
            for selection in people.values():
                if type(selection) is dict:
                    if set(selection) != {"id", "create"}:
                        raise GraphError(
                            "A saved import has invalid participant links."
                        )
                    selection = selection["id"]
                yield "people.person", selection
        source_keys = set()
        for source in row["inputs"]:
            if type(source) is not dict or not {"kind", "id"} <= source.keys():
                raise GraphError("A saved analysis has an invalid source.")
            key = source["id"]
            if type(key) is not str or not key or key in source_keys:
                raise GraphError("A saved analysis has an invalid source identity.")
            source_keys.add(key)
            yield from _snapshot_references(source)

    for row in rows.get("core.savedselection", ()):
        if row.get("working_set"):
            yield from _working_set_references(row["members"])
            continue
        # Retired selections stored flat originals as well as typed snapshots.
        for member in row["members"]:
            if type(member) is not dict:
                raise GraphError("A saved selection has an invalid member.")
            if member.get("type") == "finding":
                if (
                    member.keys() != {"type", "result_id", "item_index"}
                    or type(member["item_index"]) is not int
                    or member["item_index"] < 0
                ):
                    raise GraphError("A saved selection has an invalid finding.")
                yield "core.analysisresult", member["result_id"]
                continue
            source = member.get("source", member)
            if type(source) is not dict or not source.get("kind"):
                raise GraphError("A saved selection has an invalid source.")
            yield from _snapshot_references(source)
    for row in rows.get("phone.dailyconversationreport", ()):
        for source in row["source_ids"]:
            yield "phone.textmessageevidence", source
    for row in rows.get("phone.conversationsessionmember", ()):
        if row["context_id_snapshot"]:
            yield "phone.communicationcontext", row["context_id_snapshot"]
        if row["parent_message_id"]:
            yield "phone.textmessageevidence", row["parent_message_id"]
    for row in rows.get("phone.screenshotmessagecontext", ()):
        # This UUID is the saved analysis run, independent of any queued task.
        yield "core.analysisrun", row["import_id"]
    for row in rows.get(PAIR, ()):
        yield "people.person", row["first_person_id"]
        yield "people.person", row["second_person_id"]
    for row in rows.get("core.chatturn", ()):
        if "selected_evidence" in row["plan"]:
            from core.evidence_chat.selected import MAX_CHOICES, parse_choice

            selection = row["plan"]["selected_evidence"]
            if (
                not isinstance(selection, dict)
                or selection.keys() != {"choices", "version", "digest"}
                or selection["version"] != 1
                or not isinstance(selection["digest"], str)
                or not re.fullmatch("[0-9a-f]{64}", selection["digest"])
                or not isinstance(selection["choices"], list)
                or not 1 <= len(selection["choices"]) <= MAX_CHOICES
            ):
                raise GraphError("Invalid saved chat selection.")
            for token in selection["choices"]:
                try:
                    kind, key, extra = parse_choice(token)
                except ValidationError as exc:
                    raise GraphError("Invalid saved chat selection.") from exc
                if kind == "document":
                    yield "core.analysisresult", key
                    yield "document.documentevidence", extra[0]
                elif kind == "finding":
                    yield "core.analysisfinding", key
                else:
                    yield "phone.conversationsession", key
        for key, model in (
            ("saved_extraction", "core.analysisrun"),
            ("updated_from", "core.chatturn"),
            ("recalled_turn", "core.chatturn"),
            ("scoped_clarification", "core.chatturn"),
        ):
            if row["plan"].get(key):
                yield model, row["plan"][key]
        for key, model in (
            ("recalled_sources", "core.chatsource"),
            ("history_turns", "core.chatturn"),
        ):
            items = row["plan"].get(key, [])
            if type(items) is not list:
                raise GraphError("A saved reply has invalid history references.")
            for identifier in items:
                yield model, identifier


def _working_set_references(members):
    from core.models import SavedSelection

    if not isinstance(members, list) or len(members) > SavedSelection.MAX_MEMBERS:
        raise GraphError("Invalid working set size.")
    seen = set()
    for member in members:
        match member:
            case {"source": {"kind": kind, "evidence_id": key} as source} if (
                len(member) == 1 and len(source) == 2
            ):
                label = typed_kind(kind)
                index = None
            case {"result_id": key, "item_index": index} if (
                len(member) == 2 and type(index) is int and 0 <= index < 2**31
            ):
                label = "core.analysisresult"
            case _:
                raise GraphError("Invalid working set reference.")
        record_uuid(key)
        if (label, key, index) in seen:
            raise GraphError("Duplicate working set reference.")
        seen.add((label, key, index))
        yield label, key


def _locator_references(locator, case_id):
    if type(locator) is not dict:
        raise GraphError("A saved source locator is invalid.")
    # A historical context row with no material can have no locator.
    if not locator:
        return
    surface = locator.get("surface")
    label = (
        {
            "attachment": "phone.callevidenceattachment",
            "report": "core.analysisresult",
            "finding": "core.analysisfinding",
            "passage": "core.extractedpassage",
            "trip": "geo.vehicletrip",
            "social": "socialmedia.socialaccount",
        }.get(surface)
        if type(surface) is str
        else None
    )
    if surface == "original":
        label = typed_kind(locator.get("kind"))
    elif surface == "record":
        kind = locator.get("kind")
        if locator.get("record_surface") == "social" and kind == "person":
            # The account is the cited row. Its owner is the linked case record.
            label = "socialmedia.socialaccount"
            yield "people.person", locator.get("evidence_id")
        elif (
            locator.get("record_surface") == "record"
            and locator.get("evidence_id") == locator.get("pk")
            and type(kind) is str
        ):
            label = RECORDS.get(kind)
    elif type(surface) is str and surface in ANNOTATIONS:
        if (
            locator.get("kind") != surface
            or locator.get("evidence_id") is not None
            or (surface == "case" and locator.get("pk") != case_id)
        ):
            raise GraphError("A saved annotation has an invalid target.")
        label = ANNOTATIONS[surface]
        if surface == "note" and locator.get("chat_turn_id") is not None:
            yield "core.chatturn", locator["chat_turn_id"]
    if not label or not locator.get("pk"):
        raise GraphError("A saved source locator has an unknown target.")
    yield label, locator["pk"]
    if locator.get("result_id"):
        yield "core.analysisresult", locator["result_id"]
    if locator.get("session_id"):
        yield "phone.conversationsession", locator["session_id"]
    deps = locator.get("dependencies", [])
    if type(deps) is not list:
        raise GraphError("A saved source locator has invalid dependencies.")
    for dep in deps:
        if type(dep) is not dict or not {"id", "kind"} <= dep.keys():
            raise GraphError("A saved source locator has invalid dependencies.")
        yield typed_kind(dep["kind"]), dep["id"]


def missing_references(graph):
    rows = graph["records"]
    known = record_ids(rows)
    missing = defaultdict(set)
    disk = isinstance(rows, DiskRecords)
    remaining_header = min(MAX_MANIFEST, rows.metadata_limit) if disk else None
    for label, identifier in _typed_references(rows):
        present = type(identifier) is str and identifier in known.get(label, ())
        if not disk or not present:
            record_uuid(identifier)
        if present or identifier in missing[label]:
            continue
        if remaining_header is not None:
            # Each missing reference must fit in the bounded metadata header.
            remaining_header -= (
                len(label) + len(identifier) + len('{"id":"","model":""},')
            )
            if remaining_header < 0:
                raise TransferError("metadata_limit")
        missing[label].add(identifier)
    return missing


def reference_list(missing):
    return [
        {"model": label, "id": identifier}
        for label in sorted(missing)
        for identifier in sorted(missing[label])
    ]


def source_unavailable(graph):
    missing = missing_references(graph)
    for label, pks in missing.items():
        for batch in batched(pks, BATCH, strict=False):
            query = record_model(label)._base_manager.filter(pk__in=batch)
            local = case_records(label, graph["case_id"]).filter(pk__in=batch)
            if query.exclude(pk__in=local.values("pk")).exists():
                raise GraphError("A saved source points outside the source case.")
    return reference_list(missing)
