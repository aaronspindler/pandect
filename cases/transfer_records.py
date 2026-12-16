"""Wire identities, model fields and portable history shared by transfer stages."""

import re
from collections import Counter
from uuid import UUID, uuid5

from django.apps import apps
from django.db.models import Q

from core.evidence.types import KINDS

from .record_scope import case_paths
from .transfer_graph_schema import FIELDS
from .transfer_large_records import DiskRecords

HASH = re.compile(r"[0-9a-f]{64}\Z")
EVIDENCE = frozenset(model._meta.label_lower for model in KINDS.values())
ACTOR = "accounts.user"
PAIR = "phone.conversationpairrevision"
DAILY = "phone.dailyconversationreport"
ARTIFACT = "core.analysisartifact"
SHERLOCK_SCAN = "socialmedia.sherlockscan"
MESSAGE_ATTACHMENT = "phone.messageimageattachment"
MESSAGE_GROUP = "phone.conversationmessagegroup"
MESSAGE_MEMBERSHIP = "phone.conversationmessagemembership"
MESSAGE_MEDIA_FIELDS = {"audio_id", "document_id"}
INSTAGRAM_SOURCE = "phone.instagramsource"
INSTAGRAM_THREAD = "phone.instagramthread"
TEXT_MESSAGE = "phone.textmessageevidence"
WRITTEN_ATTRIBUTION = "text.writtenattribution"
FILE_NAMESPACE = UUID("6e94f32d-b46e-4c56-b38c-dc4563c6beb0")
CALL_EVIDENCE = {"phone.phonecallevidence", "phone.facetimeevidence"}
BATCH = 500
CHAT_SEARCH_FLAGS = (
    "exact_incomplete",
    "exact_unavailable",
    "related_unavailable",
    "related_unverified",
    "search_preparing",
)
OMISSIONS = (
    SHERLOCK_SCAN,
    "core.caseanalysisbatch",
    "core.analysisrun",
    "core.chatturn",
    "core.chatanalysisproposal",
    "phone.callhistoryimport",
    "phone.conversationgrouping",
    "phone.screenshotimportreview",
    "phone.messageimportfile",
    "phone.instagramstagedfile",
    "phone.dailyconversationreport",
    "geo.vehiclelocationimport",
    "geo.vehicletripgeneration",
)


class GraphError(ValueError):
    """A case graph cannot be transferred safely."""


def record_model(label):
    return apps.get_model(label)


def record_fields(label):
    model = record_model(label)
    by_name = {field.attname: field for field in model._meta.concrete_fields}
    return [by_name[name] for name in FIELDS[label].split()]


def case_records(label, case_id):
    query = record_model(label)._base_manager.all()
    path = case_paths(query.model)[0]
    return query.filter(**{path: case_id})


def graph_summary(records, files):
    counts = Counter()
    for label in EVIDENCE:
        for row in records.get(label, ()):
            counts[
                "archived_evidence" if row["is_archived"] else "active_evidence"
            ] += 1
    return dict(counts) | {
        "active_evidence": counts["active_evidence"],
        "archived_evidence": counts["archived_evidence"],
        "people": len(records.get("people.person", ())),
        "vehicles": len(records.get("vehicle.vehicle", ())),
        "findings": len(records.get("core.analysisfinding", ())),
        "notes": len(records.get("core.importantnote", ())),
        "chats": len(records.get("core.evidencechat", ())),
        "records": sum(map(len, records.values())),
        "files": len(files),
    }


def graph_file_id(label, record_id):
    return str(uuid5(FILE_NAMESPACE, f"{label}:{record_id}"))


def _historical_execution(value):
    """Keep reader-visible model provenance without a reusable provider route."""
    if type(value) is not dict:
        raise GraphError("Invalid saved execution in case package.")
    return {
        key: value[key]
        for key in ("backend", "location", "model", "provider", "purpose", "effort")
        if key in value and isinstance(value[key], str)
    }


def historical_fields(label, row):
    if label == "core.analysisrun":
        parameters = row["parameters"].copy()
        parameters.pop("_external_approval", None)
        if "_execution" in parameters:
            parameters["_execution"] = _historical_execution(parameters["_execution"])
        row["parameters"] = parameters
    elif label == "core.analysisresult":
        provenance = row["provenance"].copy()
        provenance.pop("external_approval", None)
        provenance.pop("external_services_revision", None)
        if "execution" in provenance:
            provenance["execution"] = _historical_execution(provenance["execution"])
        row["provenance"] = provenance
    elif label == "core.caseanalysisbatch":
        scope = row["scope"]
        row["scope"] = {
            key: value
            for key, value in scope.items()
            if key
            not in {
                "_cursor",
                "approval",
                "executions",
                "external_approvals",
                "external_grants",
                "search_revision",
                "token",
            }
        }
        if scope.get("type") == "message_leads":
            row["scope"].pop("execution", None)
            row["scope"].pop("grant", None)
    elif label == "core.chatturn":
        row["execution"] = _historical_execution(row["execution"])
        row["plan"] = {
            key: value
            for key, value in row["plan"].items()
            if key
            in {
                "timezone",
                "agent_version",
                "exact_count",
                "count_revision",
                *CHAT_SEARCH_FLAGS,
                "updated_from",
                "coverage",
                "cutoff_versions",
                "explicit_population_review",
                "filters",
                "history_digest",
                "history_sources_pinned",
                "history_turns",
                "literal",
                "recalled_sources",
                "recalled_turn",
                "review_kind",
                "review_version",
                "selected_evidence",
                "claim_support",
                "recorded_selection",
                "saved_extraction",
                "scoped_clarification",
            }
        }
    elif label == "geo.vehicletripgeneration" and row["geocode_status"] in {
        "pending",
        "queued",
        "running",
    }:
        row["geocode_status"] = "disabled"
        row["geocode_requested_by_id"] = None
    elif label == "core.chatanalysisproposal" and row["status"] == "approved":
        # Approved proposals with a completed linked result remain viewable. A
        # missing continuation or result must not resume the source authority.
        if row["continuation_id"] is None:
            row["status"] = "stopped"
    elif label == "phone.screenshotimportreview":
        row["state"] = {
            key: value
            for key, value in row["state"].items()
            if key in {"published", "people", "image_order", "published_revisions"}
        }
    return row


def record_ids(records):
    if isinstance(records, DiskRecords):
        return {label: rows.ids() for label, rows in records.items()}
    return {label: {row["id"] for row in rows} for label, rows in records.items()}


def record_uuid(value):
    if type(value) is not str or len(value) != 36:
        raise GraphError("Invalid record identity in case package.")
    try:
        identifier = UUID(value)
    except ValueError:
        raise GraphError("Invalid record identity in case package.") from None
    if str(identifier) != value:
        raise GraphError("Invalid record identity in case package.")
    return identifier


def note_parents(case_id):
    return (
        record_model("core.importantnote")
        .objects.filter(item__case_id=case_id, item__chat_turn_id__isnull=False)
        .values("item__chat_turn_id")
    )


def available_replies(case_id, *, count_annotations=None):
    from core.evidence_chat.services import reply_available

    query = case_records("core.chatturn", case_id).filter(status="complete")
    query = query.select_related("case", "chat").order_by("pk")
    if count_annotations is not None:
        query = query.annotate(has_notes=Q(pk__in=note_parents(case_id)))
    try:
        current = []
        for row in query.iterator():
            if reply_available(row):
                current.append(str(row.pk))
            elif (
                count_annotations is not None
                and row.has_notes
                and row.plan.get("exact_count")
                and not row.plan["exact_count"]["body_only"]
                and reply_available(row, for_annotation=True)
            ):
                count_annotations.append(str(row.pk))
        return current
    except KeyError, ValueError, TypeError, AttributeError:
        raise GraphError("A saved reply could not be verified.") from None
