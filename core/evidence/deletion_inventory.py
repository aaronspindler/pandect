"""Build a bounded inventory and fingerprint for a collected deletion plan."""

import hashlib
import json
from itertools import chain

from django.db import transaction
from django.db.models import Q

from cases.deletion import (
    CaseDeletionBlocked,
    CaseDeletionTooLarge,
    collected_querysets,
    outside_case,
)
from cases.models import BriefRevision, FollowUp, FollowUpChange
from core.analysis.operations import OPERATIONS
from core.evidence.deletion_plan import CASE_CONFLICT, bounded_rows
from core.evidence.types import KIND_LABELS, KINDS
from core.models import AnalysisRun, ImportantItem, ImportantNote, SavedSelection
from core.storage import case_storage_key
from geo.models import VehicleLocationImportRow
from phone.models import CallHistoryRow, CommunicationContext, DailyConversationReport
from socialmedia.models import SherlockReview

MODEL_KINDS = {model: kind for kind, model in KINDS.items()}
INVENTORY_LABELS = {
    "analysisfinding": "Searchable finding",
    "analysisfindingsource": "Finding source reference",
    "analysisartifact": "Generated file record",
    "extractedpassage": "Extracted text",
    "gatewayrequest": "Processing usage",
    "communicationcontext": "Imported message source context",
    "messageimageattachment": "Imported message attachment link",
    "messageimportfile": "Staged conversation attachment",
    "instagramthread": "Imported Instagram conversation",
    "instagramsource": "Instagram export page membership",
    "instagramreview": "Instagram import review",
    "instagramstagedfile": "Staged Instagram file",
    "screenshotimportreview": "Screenshot import review",
    "screenshotmessagecontext": "Screenshot message context",
    "screenshotmessagesource": "Screenshot message region",
    "conversationmessagegroup": "Conversation match",
    "conversationmessagemembership": "Conversation match membership",
    "timecomparison": "Recorded time comparison",
    "callevidenceattachment": "Retained call material",
    "travelmanifest": "Travel manifest review",
    "travelerlink": "Reviewed traveler link",
    "callhistoryimport": "Call history import",
    "callhistoryrow": "Call import review row",
    "callpersonlink": "Investigator call party link",
    "importantitem": "Important item",
    "importantnote": "Important item note",
    "tripaddressassessment": "Trip address assessment",
    "tripaddressassessmentsource": "Trip address observation link",
    "vehiclelocationgpslink": "miTrail GPS source link",
    "chatturn": "Evidence chat question and reply",
    "chatanalysisproposal": "Evidence chat analysis proposal",
    "extractionreuse": "Shared extraction request",
    "chatsource": "Chat review source",
    "chatmatch": "Chat match and citation",
    "evidencechat": "Evidence chat",
}


def _record_rows(model, objects, using):
    """Fetch only inventory labels/identities, never original bodies or raw CSV JSON."""
    fields = {f.name for f in model._meta.fields}
    wanted = fields.intersection(
        {
            "title",
            "is_archived",
            "file",
            "permanent_key",
            "original_filename",
            "sha256",
            "audio_sha256",
            "kind",
            "operation",
            "status",
            "number",
            "source_row",
            "batch",
            "run",
            "result",
            "message",
            "evidence_kind",
            "evidence_id",
            "finding_result",
            "item_index",
            "chat_turn",
            "item",
        }
    )
    for rows in collected_querysets(model, objects, using):
        if model is DailyConversationReport:
            yield from rows.values(
                "id", "day", membership_omitted=Q(source_ids=[])
            ).iterator(chunk_size=500)
            continue
        yield from rows.values("id", *wanted).iterator(chunk_size=500)


def _hosted_deletion_entries(plan, collector):
    from core.models import HostedSearchIndex, HostedSearchItem, HostedSearchSource

    indexes = HostedSearchIndex.objects.filter(
        case_key=plan.item.case_id, retired=False, r2_bucket=""
    )
    if transaction.get_connection().in_atomic_block:
        indexes = indexes.select_for_update()
    active_ids = bounded_rows(indexes.values_list("id", flat=True), collector)
    if not active_ids:
        return

    def message_receipts(keys):
        # A grouped message's passage belongs to the first message in its group.
        members = HostedSearchSource.objects.filter(
            index_id__in=active_ids,
            surface="original",
            kind="text-message",
            source_key__in=keys,
            group_leader__isnull=False,
        )
        return HostedSearchItem.objects.filter(
            Q(source__source_key__in=keys)
            | Q(source_id__in=members.values("group_leader_id")),
            source__index_id__in=active_ids,
            source__surface="original",
            source__kind="text-message",
        )

    withdrawn = set()
    surfaces = {
        "importantnote": "note",
        "analysisreview": "review",
        "analysisresult": "report",
        "analysisfinding": "finding",
        "extractedpassage": "passage",
        "callevidenceattachment": "attachment",
        "vehicletrip": "trip",
    }
    for model, objects in collector.data.items():
        kind = MODEL_KINDS.get(model)
        surface = "original" if kind else surfaces.get(model._meta.model_name)
        if surface is None:
            continue
        receipts = HostedSearchItem.objects.filter(
            source__index_id__in=active_ids, source__surface=surface
        )
        if kind:
            receipts = receipts.filter(source__kind=kind)
        for group in collected_querysets(model, objects, collector.using):
            keys = group.values("pk")
            affected = (
                message_receipts(keys)
                if kind == "text-message"
                else receipts.filter(source__source_key__in=keys)
            )
            for pk in affected.values_list("pk", flat=True).iterator():
                if kind == "text-message":
                    if pk in withdrawn:
                        continue
                    withdrawn.add(pk)
                yield {
                    "action": "Queue hosted removal",
                    "type": "Cloudflare search passage",
                    "name": "Private passage and indexing receipt",
                    "id": str(pk),
                }

    refresh = message_receipts(plan.refresh_message_ids)
    for pk in refresh.values_list("pk", flat=True).iterator():
        if pk not in withdrawn:
            yield {
                "action": "Refresh hosted passage",
                "type": "Cloudflare search passage",
                "name": "Refresh the surviving message from its current sources",
                "id": str(pk),
            }


def _record_name(model, row):
    if model is DailyConversationReport:
        name = f"Daily conversation report · {row['day']}"
        if row["membership_omitted"]:
            return f"{name} · possible source match from an older report"
        return name
    if model in MODEL_KINDS:
        return row["title"] + (" · Archived" if row["is_archived"] else "")
    if model is ImportantItem:
        if row["chat_turn"]:
            return f"Chat reply · {row['chat_turn']}"
        if row["finding_result"]:
            return f"Finding {row['item_index'] + 1} · result {row['finding_result']}"
        return f"{KIND_LABELS[row['evidence_kind']]} evidence · {row['evidence_id']}"
    if model is ImportantNote:
        return f"Note · important item {row['item']}"
    if model is AnalysisRun:
        operation = OPERATIONS.get(row["operation"])
        return (
            (operation.label if operation else "Analysis")
            + " · "
            + dict(AnalysisRun.Status.choices).get(row["status"], row["status"])
        )
    if model._meta.model_name == "travelerlink":
        return f"Travel manifest · CSV row {row['source_row']}"
    if model in (VehicleLocationImportRow, CallHistoryRow):
        return f"CSV review row {row['number']} · import {row['batch']}"
    if model._meta.model_name == "vehiclelocationgpslink":
        return f"miTrail Detailed History · CSV row {row['source_row']}"
    if model is CommunicationContext:
        return (
            f"Imported message context · row {row['source_row']} · "
            f"message {row['message']}"
        )
    if row.get("original_filename"):
        return row["original_filename"]
    if row.get("run"):
        return f"{model._meta.verbose_name} · analysis {row['run']}"
    if row.get("result"):
        return f"{model._meta.verbose_name} · result {row['result']}"
    return str(model._meta.verbose_name).capitalize()


def _inventory_updates(plan, surviving_matches, add_entry):
    collector, item = plan.collector, plan.item
    plan.counts["updates"] = 0
    for group_id, anchor_id, representative in surviving_matches:
        name = (
            f"Keep the match with message {representative}"
            if representative
            else "Keep the match in history with no active message"
        )
        add_entry(
            {
                "action": "Update",
                "type": "Conversation match",
                "name": name,
                "id": str(group_id),
                "anchor": str(anchor_id) if anchor_id else None,
                "representative": str(representative) if representative else None,
            }
        )
        plan.counts["updates"] += 1
    for pk in plan.clear_source_descriptions:
        add_entry(
            {
                "action": "Update",
                "type": "Imported message source description",
                "name": "Clear generated description of removed CSV row",
                "id": str(pk),
            }
        )
        plan.counts["updates"] += 1
    for message_id, context_id in plan.message_source_updates:
        add_entry(
            {
                "action": "Update",
                "type": "Imported message source context",
                "name": f"Use surviving source for message {message_id}",
                "id": str(context_id),
            }
        )
        plan.counts["updates"] += 1
    for (db_field, value), groups in collector.field_updates.items():
        removed = {obj.pk for obj in collector.data.get(db_field.model, [])}
        for group in groups:
            for rows in collected_querysets(db_field.model, group, collector.using):
                if outside_case(rows, item.case_id):
                    raise CaseDeletionBlocked(CASE_CONFLICT)
                for pk in (
                    rows.exclude(pk__in=removed).values_list("pk", flat=True).iterator()
                ):
                    add_entry(
                        {
                            "action": "Update",
                            "type": str(db_field.model._meta.verbose_name),
                            "name": f"Clear {db_field.verbose_name} reference",
                            "id": str(pk),
                            "field": db_field.name,
                            "value": value,
                        }
                    )
                    plan.counts["updates"] += 1


def _inventory_records(plan, add_entry):
    collector, item = plan.collector, plan.item
    private_files = []
    for model, objects in collector.data.items():
        for row in _record_rows(model, objects, collector.using):
            name = _record_name(model, row)
            label = (
                KIND_LABELS[MODEL_KINDS[model]] + " evidence"
                if model in MODEL_KINDS
                else INVENTORY_LABELS.get(
                    model._meta.model_name, str(model._meta.verbose_name).capitalize()
                )
            )
            entry = {
                "action": "Delete record",
                "type": label,
                "name": name,
                "id": str(row["id"]),
            }
            add_entry(entry)
            plan.counts["records"] += 1
            for field_name, storage_model in (
                ("file", model._meta.model_name),
                ("permanent_key", None),
            ):
                key = row.get(field_name)
                if not key:
                    continue
                if not case_storage_key(key, item.case_id, model_name=storage_model):
                    raise CaseDeletionBlocked(CASE_CONFLICT)
                if field_name == "permanent_key":
                    private_files.append(f"{row['id']}:{key}")
                    file_name = "Reserved Instagram publication copy, if present"
                else:
                    private_files.append(key)
                    file_name = row.get("original_filename") or (
                        "Generated " + row.get("kind", "file").replace("_", " ")
                    )
                add_entry(
                    {
                        "action": "Delete file",
                        "type": label,
                        "name": file_name,
                        "id": str(row["id"]),
                        "sha256": row.get("audio_sha256") or row.get("sha256", ""),
                    }
                )
                plan.counts["files"] += 1
    for entry in _hosted_deletion_entries(plan, collector):
        add_entry(entry)
    return private_files


def _inventory_retained_references(plan, roots, runs, add_entry):
    collector, item = plan.collector, plan.item
    evidence_keys = {
        (root_kind, obj.pk) for root_kind, objects in roots.items() for obj in objects
    }
    refs = {f"{kind}:{pk}" for kind, pk in evidence_keys}
    revisions = BriefRevision.objects.filter(case_id=item.case_id)
    collector.check_rows(revisions)
    for revision in revisions.only(
        "title", "number", "exhibits", "reviewed_at"
    ).iterator(chunk_size=8):
        for exhibit in revision.exhibits:
            if exhibit["ref"] in refs:
                add_entry(
                    {
                        "action": "Retain unavailable reference",
                        "type": "Case brief exhibit",
                        "name": f"{revision.title} · Revision {revision.number}",
                        "id": str(revision.pk),
                        "reviewed_at": revision.reviewed_at,
                        "reference": exhibit["ref"],
                        "version": exhibit["version"],
                    }
                )
    for root_kind, objects in roots.items():
        citations = SherlockReview.objects.filter(
            evidence_kind=root_kind, evidence_id__in=[obj.pk for obj in objects]
        )
        if outside_case(citations, item.case_id):
            raise CaseDeletionBlocked(CASE_CONFLICT)
        for citation in citations.only(
            "pk", "evidence_title", "evidence_id", "evidence_sha256"
        ).iterator():
            add_entry(
                {
                    "action": "Retain unavailable reference",
                    "type": "Sherlock review citation",
                    "name": citation.evidence_title,
                    "id": str(citation.pk),
                    "source_id": str(citation.evidence_id),
                    "sha256": citation.evidence_sha256,
                }
            )
    result_ids = {str(key) for key in runs.values_list("result__pk", flat=True)}
    for records in (
        FollowUp.objects.filter(case_id=item.case_id).values_list(
            "id", "question", "sources"
        ),
        FollowUpChange.objects.filter(
            task__case_id=item.case_id, status="resolved"
        ).values_list("id", "task__question", "sources"),
    ):
        collector.check_rows(records)
        for key, question, sources in records.iterator(chunk_size=64):
            affected = {ref: version for ref, version in sources.items() if ref in refs}
            if sources.get("result_id") in result_ids:
                affected = sources
            if affected:
                add_entry(
                    {
                        "action": "Retain unavailable reference",
                        "type": "Follow-up citation",
                        "name": question,
                        "id": str(key),
                        "reference": affected,
                    }
                )
    impacts = _selection_deletion_impacts(
        item.case_id,
        evidence_keys,
        result_ids,
        collector=collector,
    )
    for impact in impacts:
        add_entry(
            {
                "action": "Retain unavailable references",
                "type": "Working set" if impact["working_set"] else "Shared selection",
                "name": impact["name"],
                "id": impact["id"],
                "revision": impact["revision"],
                "members": impact["members"],
            }
        )


def _fingerprint_inventory(plan, private_files):
    plan.entries.sort(
        key=lambda row: (row["action"], row["type"], row["id"], row["name"])
    )
    digest = hashlib.sha256()
    for row in chain(plan.entries, sorted(private_files)):
        digest.update(json.dumps(row, sort_keys=True, default=str).encode())
        digest.update(b"\n")
    plan.fingerprint = digest.hexdigest()


def _selection_deletion_impacts(case_id, evidence_keys, result_ids, *, collector):
    """Inventory references that will remain as unavailable selection members."""
    evidence_keys = {(kind, str(key)) for kind, key in evidence_keys}
    candidates = SavedSelection.objects.filter(case_id=case_id)
    collector.check_rows(candidates)
    for selection in candidates.only(
        "pk", "name", "revision", "members", "working_set"
    ).iterator(chunk_size=4):
        affected = []
        for index, member in enumerate(selection.members):
            source = member.get("source") or member
            if (
                (source.get("kind"), source.get("evidence_id", source.get("id")))
                in evidence_keys
                or source.get("result_id") in result_ids
                or member.get("result_id") in result_ids
            ):
                affected.append({"index": index, "reference": member})
        if affected:
            yield {
                "id": str(selection.pk),
                "working_set": selection.working_set,
                "name": selection.name,
                "revision": selection.revision,
                "members": affected,
            }


def build_inventory(plan, roots, runs, surviving_matches, byte_limit):
    """Bind the review to all affected rows, retained references and private files."""
    collector = plan.collector

    def add_entry(entry):
        collector.reserve(1)
        plan.inventory_bytes += len(json.dumps(entry, default=str).encode()) + 1
        if plan.inventory_bytes > byte_limit:
            raise CaseDeletionTooLarge
        plan.entries.append(entry)

    _inventory_updates(plan, surviving_matches, add_entry)
    private_files = _inventory_records(plan, add_entry)
    _inventory_retained_references(plan, roots, runs, add_entry)
    _fingerprint_inventory(plan, private_files)
    return plan
