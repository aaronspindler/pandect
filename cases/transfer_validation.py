"""Validate the portable schema, reconstruct relationships and verify artifacts."""

from collections import OrderedDict
from contextlib import nullcontext
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import datetime
from functools import lru_cache
from hashlib import sha256
from time import monotonic
from types import SimpleNamespace

from django.core.exceptions import ValidationError
from django.db import models
from django.utils.functional import SimpleLazyObject
from django.utils.timezone import is_naive

from core.analysis.errors import AnalysisError
from core.evidence.types import FILE_KINDS, KINDS
from core.storage import canonical_bytes

from .transfer_archive import MAX_FILES, MAX_MANIFEST, MAX_RECORDS, TransferError
from .transfer_attribution import actor_records
from .transfer_graph_schema import FIELDS
from .transfer_integrity import (
    check_relationships,
    check_sherlock,
    check_telegram,
    check_telegram_files,
    receipt_document,
)
from .transfer_large_archive import MAX_LARGE_RECORDS
from .transfer_large_records import DiskRecords
from .transfer_records import (
    ACTOR,
    ARTIFACT,
    CALL_EVIDENCE,
    HASH,
    INSTAGRAM_SOURCE,
    MESSAGE_ATTACHMENT,
    MESSAGE_GROUP,
    MESSAGE_MEDIA_FIELDS,
    OMISSIONS,
    TEXT_MESSAGE,
    GraphError,
    graph_file_id,
    graph_summary,
    record_fields,
    record_model,
    record_uuid,
)
from .transfer_references import missing_references, reference_list

RELATED_RECORD_CACHE_BYTES = 2 * MAX_MANIFEST
MAX_RECEIPT_FILES = 128
MAX_RECEIPT_BYTES = 256 * 1024**2
RECEIPT_SECONDS = 45
MAX_FLIGHT_FILES = 128
MAX_FLIGHT_BYTES = 256 * 1024**2
FLIGHT_SECONDS = 45
MAX_ORDER_REPLAY_FILES = 128
MAX_ORDER_REPLAY_BYTES = 256 * 1024**2
ORDER_REPLAY_SECONDS = 45
MAX_REFERENCE_FILES = 128
MAX_REFERENCE_BYTES = 256 * 1024**2
REFERENCE_SECONDS = 45


def validate_data(value, depth=0):
    if depth > 45:
        raise GraphError("A case record exceeds the supported nesting limit.")
    if isinstance(value, dict):
        for key, item in value.items():
            if type(key) is not str:
                raise GraphError("Case records must have named fields.")
            validate_data(key, depth + 1)
            validate_data(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            validate_data(item, depth + 1)
    elif isinstance(value, str):
        if "\x00" in value:
            raise GraphError("Case records contain unsupported text.")
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise GraphError("Case records contain unsupported text.") from None
    elif type(value) is float:
        if not float("-inf") < value < float("inf"):
            raise GraphError("Case records contain an unsupported number.")
    elif value is not None and type(value) not in {int, bool}:
        raise GraphError("Case records contain an unsupported value.")


def _actor_index(actors):
    if type(actors) is not list or len(actors) > MAX_RECORDS:
        raise GraphError("Invalid historical actor list.")
    try:
        return actor_records(actors)
    except ValueError:
        raise GraphError("Invalid historical actor.") from None


def file_index(files):
    if type(files) is not list:
        raise GraphError("Invalid file inventory.")
    if len(files) > MAX_FILES:
        raise TransferError("file_limit")
    index = {}
    for file in files:
        if type(file) is not dict or set(file) != {"id", "sha256", "size", "model"}:
            raise GraphError("Invalid file inventory.")
        identifier = file["id"]
        record_uuid(identifier)
        if (
            identifier in index
            or type(file["size"]) is not int
            or not 0 < file["size"] <= 1024**3
            or type(file["sha256"]) is not str
            or HASH.fullmatch(file["sha256"]) is None
            or type(file["model"]) is not str
        ):
            raise GraphError("Invalid file inventory.")
        index[identifier] = file
    return index


def _field_value(field, value, actors):
    if value is None:
        if field.null:
            return None
        raise GraphError("A required field is missing from the case package.")
    if isinstance(field, models.ForeignKey):
        identifier = record_uuid(value)
        if field.related_model._meta.label_lower == ACTOR and value not in actors:
            raise GraphError("The case package has an unknown historical actor.")
        return identifier
    if isinstance(field, models.UUIDField):
        return record_uuid(value)
    if isinstance(field, models.JSONField):
        default = field.default
        if default in (dict, list) and type(value) is not default:
            raise GraphError("Invalid structure in a retained case record.")
        return value
    if isinstance(field, models.BooleanField) and type(value) is not bool:
        raise GraphError("Invalid field value in case package.")
    if isinstance(field, models.IntegerField) and type(value) is not int:
        raise GraphError("Invalid field value in case package.")
    if (
        isinstance(
            field,
            models.CharField
            | models.TextField
            | models.DateField
            | models.DurationField
            | models.DecimalField
            | models.FileField,
        )
        and type(value) is not str
    ):
        raise GraphError("Invalid field value in case package.")
    try:
        converted = field.to_python(value)
        field.run_validators(converted)
    except ValidationError, TypeError, ValueError, ArithmeticError:
        raise GraphError("Invalid field value in case package.") from None
    if isinstance(converted, datetime) and is_naive(converted):
        raise GraphError("A timestamp has no time zone.")
    if field.choices and converted not in dict(field.flatchoices):
        if converted not in field.empty_values:
            raise GraphError("Unknown status or choice in case package.")
    return converted


class _DiskInstances:
    """Materialize one row at a time, with a small cache for related rows."""

    def __init__(self, records, actors):
        self.records = records
        self.actors = actors
        self.fields = {label: record_fields(label) for label in FIELDS}
        self.cache = OrderedDict()
        self.cache_bytes = 0

    def build(self, label, record):
        item = _make_instance(label, self.fields[label], record, self.actors)
        for field in self.fields[label]:
            if isinstance(field, models.ForeignKey):
                target = field.related_model._meta.label_lower
                pk = getattr(item, field.attname)
                if target != ACTOR and pk is not None:
                    field.set_cached_value(
                        item,
                        SimpleLazyObject(
                            lambda target=target, pk=pk: self.lookup(target, pk)
                        ),
                    )
        return item

    def lookup(self, label, pk):
        identifier = str(pk)
        key = (label, identifier)
        if key in self.cache:
            self.cache.move_to_end(key)
            record, _size = self.cache[key]
        else:
            rows = self.records[label]
            record = rows.get(identifier)
            size = rows.encoded_size(identifier)
            while (
                len(self.cache) >= 128
                or self.cache_bytes + size > RELATED_RECORD_CACHE_BYTES
            ):
                _, (_, evicted_size) = self.cache.popitem(last=False)
                self.cache_bytes -= evicted_size
            # A resolved Django relation can retain another large row.
            self.cache[key] = (record, size)
            self.cache_bytes += size
        return self.build(label, record)

    def __getitem__(self, label):
        return _DiskModelRows(self, label)


class _DiskModelRows:
    def __init__(self, instances, label):
        self.instances = instances
        self.label = label
        self.rows = instances.records.get(label)

    def __contains__(self, pk):
        return self.rows is not None and str(pk) in self.rows.ids()

    def __getitem__(self, pk):
        return self.instances.lookup(self.label, pk)

    def values(self):
        for row in self.rows or ():
            yield self.instances.build(self.label, row)


def _make_instance(label, fields, record, actors):
    if label == "core.savedselection" and "working_set" not in record:
        record = dict(record, working_set=False)
    return record_model(label)(
        **{
            field.attname: _field_value(field, record.get(field.attname), actors)
            for field in fields
        }
    )


def _instances(graph, actors, files):
    records = graph["records"]
    disk = isinstance(records, DiskRecords)
    if (
        (not disk and type(records) is not dict)
        or "cases.case" not in records
        or set(records) - FIELDS.keys()
        or any(
            (not disk and type(rows) is not list) or not rows
            for rows in records.values()
        )
    ):
        raise GraphError("Invalid case record inventory.")
    if sum(map(len, records.values())) > (MAX_LARGE_RECORDS if disk else MAX_RECORDS):
        raise TransferError("record_limit")

    instances = _DiskInstances(records, actors) if disk else {}
    record_ids = {label: rows.ids() for label, rows in records.items()} if disk else {}
    used_files = set()
    case_id = record_uuid(graph["case_id"])
    case_rows = records["cases.case"]
    if len(case_rows) != 1:
        raise GraphError("The records do not match the case inventory.")
    case_row = next(iter(case_rows))
    if (
        type(case_row) is not dict
        or case_row.get("id") != graph["case_id"]
        or case_row.get("name") != graph["name"]
        or not graph["name"].strip()
    ):
        raise GraphError("The records do not match the case inventory.")
    for label in FIELDS:
        fields = record_fields(label)
        names = {f.attname for f in fields}
        allowed_names = [names]
        if label == MESSAGE_ATTACHMENT:
            allowed_names.append(names - MESSAGE_MEDIA_FIELDS)
        elif label == "core.savedselection":
            allowed_names.append(names - {"working_set"})
        elif label == TEXT_MESSAGE:
            allowed_names.append(names - {"voice_note_id"})
        relations = [
            (field.attname, field.related_model._meta.label_lower)
            for field in fields
            if isinstance(field, models.ForeignKey)
            and field.related_model._meta.label_lower != ACTOR
        ]
        rows = {}
        for record in records.get(label, ()):
            if type(record) is not dict or set(record) not in allowed_names:
                raise GraphError("Unexpected fields in a retained case record.")
            if disk:
                validate_data(record, depth=3)
                for name, target in relations:
                    if record.get(name) is not None and (
                        type(record[name]) is not str
                        or record[name] not in record_ids.get(target, ())
                    ):
                        raise GraphError(
                            "A case record has a missing or unrelated reference."
                        )
            item = _make_instance(label, fields, record, actors)
            if item.pk in rows:
                raise GraphError("Duplicate record in case package.")
            if hasattr(item, "case_id") and item.case_id != case_id:
                raise GraphError("A retained record links outside its case.")
            for field in fields:
                if not isinstance(field, models.FileField):
                    continue
                identifier = record[field.attname]
                if not identifier:
                    if label == "phone.callevidenceattachment":
                        continue
                    raise GraphError("An original is missing from the file inventory.")
                info = files.get(identifier)
                checksum = (
                    item.audio_sha256
                    if label == "phone.callevidenceattachment"
                    else item.sha256
                )
                if (
                    identifier != graph_file_id(label, item.pk)
                    or not info
                    or identifier in used_files
                    or info["model"] != item._meta.model_name
                    or info["sha256"] != checksum
                    or (label != ARTIFACT and item.byte_size != info["size"])
                ):
                    raise GraphError("A file does not match its retained record.")
                used_files.add(identifier)
            if not disk:
                rows[item.pk] = item
        if not disk:
            instances[label] = rows

    if used_files != files.keys():
        raise GraphError("The records do not match the case inventory.")
    if disk:
        return instances

    for label, rows in instances.items():
        for field in record_fields(label):
            if not isinstance(field, models.ForeignKey):
                continue
            target = field.related_model._meta.label_lower
            if target == ACTOR:
                continue
            target_rows = instances.get(target, {})
            for item in rows.values():
                pk = getattr(item, field.attname)
                if pk is None:
                    continue
                parent = target_rows.get(pk)
                if parent is None:
                    raise GraphError(
                        "A case record has a missing or unrelated reference."
                    )
                field.set_cached_value(item, parent)
    return instances


def validated_instances(graph):
    if (
        type(graph) is not dict
        or set(graph) - {"available_count_annotations"}
        != {
            "case_id",
            "name",
            "summary",
            "omissions",
            "actors",
            "records",
            "files",
            "unavailable",
            "available_replies",
        }
        or type(graph["name"]) is not str
        or type(graph["summary"]) is not dict
        or type(graph["omissions"]) is not dict
    ):
        raise GraphError("Invalid case inventory.")
    disk = isinstance(graph["records"], DiskRecords)
    record_limit = MAX_LARGE_RECORDS if disk else MAX_RECORDS
    if any(
        key not in OMISSIONS or type(value) is not int or not 0 < value <= record_limit
        for key, value in graph["omissions"].items()
    ):
        raise GraphError("Invalid case inventory.")
    if disk:
        validate_data({key: value for key, value in graph.items() if key != "records"})
    else:
        validate_data(graph)
    actors = _actor_index(graph["actors"])
    files = file_index(graph["files"])
    instances = _instances(graph, actors, files)
    expected_replies = graph["available_replies"]
    annotations = graph.get("available_count_annotations", [])
    for inventory in (expected_replies, annotations):
        if (
            type(inventory) is not list
            or any(
                record_uuid(value) not in instances["core.chatturn"]
                for value in inventory
            )
            or inventory != sorted(set(inventory))
        ):
            raise GraphError("Invalid saved reply inventory.")
    if not set(annotations).isdisjoint(expected_replies):
        raise GraphError("A saved count cannot also be restricted to annotations.")
    for value in annotations:
        turn = instances["core.chatturn"][record_uuid(value)]
        count = turn.plan.get("exact_count")
        if (
            turn.status != "complete"
            or type(count) is not dict
            or count.get("body_only") is not False
            or not turn.plan.get("count_revision")
        ):
            raise GraphError("Invalid saved count annotation inventory.")
    summary = graph_summary(graph["records"], graph["files"])
    if graph["summary"] != summary or any(
        type(value) is not int for value in graph["summary"].values()
    ):
        raise GraphError("The records do not match the case inventory.")
    missing = missing_references(graph)
    if graph["unavailable"] != reference_list(missing):
        raise GraphError("Case references do not match historical source availability.")
    records = graph["records"]
    review_keys = (
        records.validation_keys()
        if disk
        and (
            "socialmedia.sherlockreview" in records
            or "socialmedia.telegramreview" in records
        )
        else nullcontext({})
    )
    with review_keys as reviewed_results:
        check_sherlock(instances, reviewed_results)
        check_telegram(instances, reviewed_results)
    relationship_keys = (
        records.validation_keys()
        if disk
        and not (
            CALL_EVIDENCE
            | {
                MESSAGE_GROUP,
                "cases.followupchange",
                TEXT_MESSAGE,
                "phone.communicationcontext",
                "document.travelmanifest",
                "document.travelerlink",
                "image.assignmentreview",
                INSTAGRAM_SOURCE,
            }
        ).isdisjoint(records)
        else nullcontext({})
    )
    with relationship_keys as relationships:
        check_relationships(instances, relationships)
    return instances


def validate(graph):
    """Verify the wire schema and relationships without trusting destination rows."""
    validated_instances(graph)
    return graph


@dataclass
class _OrderReplays:
    """One import attempt. Keep only digests of verified extractions."""

    verified: dict[bytes, bytes] = dataclass_field(default_factory=dict)
    files: int = 0
    size: int = 0
    seconds: float = 0


def _receipt_source(run, result, documents):
    """Require the original acquisition, not a second delivery of the same bytes."""
    from core.analysis.sources import Source
    from document.analysis.bagit import VERSION, delivery_problem

    inputs = run["inputs"]
    reported = result["provenance"].get("reported_source")
    provenance = {
        "operation": "bagit_receipt",
        "source_inputs": inputs,
        "method_version": VERSION,
        "external_processing": False,
        "reported_source": reported,
    }
    if (
        run["method_version"] != VERSION
        or not isinstance(reported, str)
        or len(reported) > 255
        or canonical_bytes(result["provenance"]) != canonical_bytes(provenance)
        or run["status"] != result["data"]["outcome"]
    ):
        raise GraphError("Invalid delivery history in case package.")
    pk = receipt_document(inputs)
    entry = inputs[0]
    original = documents.get(str(pk))
    if original is None:
        return None  # Deleted deliveries leave their receipts unavailable.
    item = SimpleNamespace(**original)
    if entry["sha256"] != item.sha256 or delivery_problem(item):
        raise GraphError("The delivery does not match its citation.")
    # Source is editable metadata. An older receipt retains its own assertion.
    item.source = reported
    return Source(entry["id"], "document", item)


def _check_receipts(records, runs, results, open_file):
    """Compare every receipt with a bounded local replay of its staged ZIP."""
    from document.analysis.bagit import build_receipt

    documents = records.get("document.documentevidence", {})
    if not isinstance(records, DiskRecords):
        documents = {row["id"]: row for row in documents}
    verified = {}
    total = 0
    remaining = RECEIPT_SECONDS
    for result in results:
        run = runs.get(result["run_id"])
        if run["operation"] != "bagit_receipt":
            continue
        started = monotonic()
        source = _receipt_source(run, result, documents)
        if source is not None:
            item = source.item
            key = (source.id, item.source)
            if key not in verified:
                total += item.byte_size
                if (
                    len(verified) >= MAX_RECEIPT_FILES
                    or total > MAX_RECEIPT_BYTES
                    or monotonic() - started >= remaining
                ):
                    raise TransferError("receipt_limit")
                with open_file(item.file) as handle:
                    raw = handle.read(item.byte_size + 1)
                if len(raw) != item.byte_size or sha256(raw).hexdigest() != item.sha256:
                    raise GraphError("The delivery does not match its citation.")
                if monotonic() - started >= remaining:
                    raise TransferError("receipt_limit")
                expected = build_receipt(source, raw, item.sha256)
                verified[key] = sha256(canonical_bytes(expected)).digest()
            if sha256(canonical_bytes(result["data"])).digest() != verified[key]:
                raise GraphError("The receipt does not match its delivery.")
        remaining -= monotonic() - started
        if remaining <= 0:
            raise TransferError("receipt_limit")


def _check_flight_report(run, result, documents, read_email):
    """Rebuild version 1 only from the verified files in this package."""
    from core.analysis.sources import Source, source_id
    from core.parser_contract import MAX_BYTES
    from document.analysis.travel import MAX_EMAILS, build_report
    from document.email_parser import is_email_filename

    inputs = run["inputs"]
    provenance = {
        "method_version": "1",
        "operation": run["operation"],
        "external_processing": False,
        "source_inputs": inputs,
    }
    if (
        not 2 <= len(inputs) <= MAX_EMAILS
        or run["method_version"] != "1"
        or canonical_bytes(result["provenance"]) != canonical_bytes(provenance)
        or len({entry["id"] for entry in inputs}) != len(inputs)
    ):
        raise GraphError("Invalid flight comparison in case package.")
    sources = []
    for entry in inputs:
        key = record_uuid(entry.get("evidence_id"))
        if (
            entry.get("kind") != "document"
            or entry["id"] != source_id({"kind": "document", "id": key})
            or entry.get("result_id")
            or entry.get("attachment_id")
            or entry.get("geocode_candidate") is not None
        ):
            raise GraphError("Invalid flight comparison source.")
        original = documents.get(str(key))
        if original is None:
            continue  # Already recorded as missing. The report stays withheld.
        if original["sha256"] != entry.get("sha256") or not is_email_filename(
            original["original_filename"]
        ):
            raise GraphError("The retained email does not match its citation.")
        sources.append(Source(entry["id"], "document", original))

    if len(sources) != len(inputs):
        return
    if sum(source.item["byte_size"] for source in sources) > MAX_BYTES:
        raise GraphError("Flight comparison exceeds the size limit.")
    try:
        expected = build_report(
            sources,
            [
                read_email(s.item["file"], s.item["byte_size"], s.item["sha256"])
                for s in sources
            ],
        )
    except AnalysisError, OSError:
        raise GraphError("A flight email could not be verified.") from None
    if (
        canonical_bytes(result["data"]) != canonical_bytes(expected)
        or run["status"] != expected["outcome"]
    ):
        raise GraphError("The flight report does not match the original emails.")


def _check_flight_reports(records, runs, results, open_file):
    """Keep bounded parsed fields for this import only, never the original bytes."""
    from document.analysis.travel import read_message

    documents = records.get("document.documentevidence", {})
    if not isinstance(records, DiskRecords):
        documents = {row["id"]: row for row in documents}
    reads = total = 0
    remaining = FLIGHT_SECONDS

    @lru_cache(maxsize=64)
    def read_email(file_id, size, checksum):
        nonlocal reads, total
        reads += 1
        total += size
        if (
            reads > MAX_FLIGHT_FILES
            or total > MAX_FLIGHT_BYTES
            or monotonic() >= deadline
        ):
            raise TransferError("flight_limit")
        with open_file(file_id) as handle:
            raw = handle.read(size + 1)
        if len(raw) != size or sha256(raw).hexdigest() != checksum:
            raise GraphError("The retained email does not match its citation.")
        if monotonic() >= deadline:
            raise TransferError("flight_limit")
        return read_message(raw)

    for result in results:
        run = runs.get(result["run_id"])
        if run["operation"] != "travel_history":
            continue
        started = monotonic()
        deadline = started + remaining
        _check_flight_report(run, result, documents, read_email)
        remaining -= monotonic() - started
        if remaining <= 0:
            raise TransferError("flight_limit")


def _check_order_report(run, result, documents, open_file, replays):
    """Rebuild the complete comparison, including competing or skipped pages."""
    from django.conf import settings

    from core.analysis.reprocessing import describe_reprocessing_selection
    from core.analysis.sources import Source, source_id
    from document.analysis.deterministic import extract_documents
    from document.analysis.transactions import MAX_ORDER_DOCUMENTS, check_order_limits

    deadline = monotonic() + ORDER_REPLAY_SECONDS - replays.seconds
    limit = min(MAX_ORDER_DOCUMENTS, settings.PANDECT_ANALYSIS_MAX_SOURCES)
    inputs = run["inputs"]
    provenance = result["provenance"]
    if (
        not 1 <= len(inputs) <= limit
        or len({entry["id"] for entry in inputs}) != len(inputs)
        or run["external_processing"]
        or run["method_version"] not in ("6", "7", "8")
        or provenance.get("source_inputs") != inputs
        or provenance.get("operation") != run["operation"]
        or provenance.get("method_version") != run["method_version"]
        or provenance.get("external_processing") is not False
    ):
        raise GraphError("Invalid app order extraction history.")
    sources = []
    for entry in inputs:
        pk = record_uuid(entry.get("evidence_id"))
        if (
            entry["kind"] != "document"
            or entry.get("attachment_id")
            or entry.get("result_id")
            or entry.get("geocode_candidate") is not None
            or entry["id"] != source_id({"kind": "document", "id": pk})
        ):
            raise GraphError("Invalid order history citation.")
        original = documents.get(str(pk))
        if original is None:
            continue  # Missing references keep the entire review unavailable.
        if entry["sha256"] != original["sha256"]:
            raise GraphError("The document does not match its citation.")
        sources.append(Source(entry["id"], "document", SimpleNamespace(**original)))

    if len(sources) != len(inputs):
        return

    def read(source):
        if monotonic() >= deadline:
            raise TransferError("order_limit")
        with open_file(source.item.file) as stream:
            content = stream.read(source.item.byte_size + 1)
        if len(content) != source.item.byte_size:
            raise GraphError("The document does not match its citation.")
        if monotonic() >= deadline:
            raise TransferError("order_limit")
        return content, source.item.sha256

    check_order_limits(sources)
    # Selection order affects the layout budget and payment comparisons.
    key = sha256(
        canonical_bytes([run["method_version"], inputs, run["parameters"]])
    ).digest()
    if key not in replays.verified:
        replays.files += len(sources)
        replays.size += sum(source.item.byte_size for source in sources)
        if (
            replays.files > MAX_ORDER_REPLAY_FILES
            or replays.size > MAX_ORDER_REPLAY_BYTES
        ):
            raise TransferError("order_limit")
        # Replay the exact heading sets supported by the original extraction.
        expected = extract_documents(
            sources, read, booked=run["method_version"] in {"7", "8"}
        )
        describe_reprocessing_selection(
            expected, SimpleNamespace(parameters=run["parameters"])
        )
        replays.verified[key] = sha256(canonical_bytes(expected)).digest()
    if (
        result["data"]["outcome"] != run["status"]
        or sha256(canonical_bytes(result["data"])).digest() != replays.verified[key]
    ):
        raise GraphError("The app order review does not match the original documents.")


def _reference_sources(run, result, originals):
    """Bind replay to the same original acquisitions and method version."""
    from core.analysis.sources import Source, source_id
    from document.analysis.attachments import MAX_EMAILS
    from document.analysis.droid import MAX_ORIGINALS
    from document.analysis.references import check_count

    inputs = run["inputs"]
    if run["operation"] == "email_attachments":
        if not 2 <= len(inputs) <= MAX_EMAILS + 1:
            raise GraphError("Invalid email selection.")
    elif run["operation"] == "droid_report":
        if not 2 <= len(inputs) <= MAX_ORIGINALS + 1:
            raise GraphError("Invalid DROID selection.")
    else:
        check_count(run["operation"], len(inputs))
    if (
        run["method_version"] != "1"
        or run["external_processing"]
        or result["provenance"]
        != {
            "source_inputs": inputs,
            "operation": run["operation"],
            "method_version": "1",
            "external_processing": False,
        }
        or result["data"]["outcome"] != run["status"]
        or len({entry["id"] for entry in inputs}) != len(inputs)
    ):
        raise GraphError("Invalid reference check history.")
    sources = []
    for entry in inputs:
        pk = record_uuid(entry["evidence_id"])
        kind = entry["kind"]
        if (
            kind not in FILE_KINDS
            or any(
                entry.get(k) is not None
                for k in (
                    "result_id",
                    "attachment_id",
                    "geocode_candidate",
                    "review_id",
                )
            )
            or entry["id"] != source_id({"kind": kind, "id": pk})
        ):
            raise GraphError("Invalid reference check citation.")
        original = originals[kind].get(str(pk))
        if original is None:
            continue  # Missing originals keep the whole result unavailable.
        if entry["sha256"] != original["sha256"]:
            raise GraphError("The original does not match its citation.")
        sources.append(Source(entry["id"], kind, SimpleNamespace(**original)))
    return sources if len(sources) == len(inputs) else []


def _check_reference_reports(records, runs, results, open_file):
    """Repeat a distinct local selection only once per import attempt."""
    from document.analysis import attachments, droid, exhibits, references

    methods = {
        "email_references": references.email_references,
        "exhibit_inventory": exhibits.exhibit_inventory,
        "email_attachments": attachments.compare,
        "droid_report": droid.compare,
    }

    originals = {}
    for kind in FILE_KINDS:
        rows = records.get(KINDS[kind]._meta.label_lower, {})
        originals[kind] = (
            rows
            if isinstance(records, DiskRecords)
            else {row["id"]: row for row in rows}
        )
    verified = {}
    count = size = 0
    remaining = REFERENCE_SECONDS

    def read(source):
        if monotonic() >= deadline:
            raise TransferError("reference_limit")
        with open_file(source.item.file) as handle:
            raw = handle.read(source.item.byte_size + 1)
        if (
            len(raw) != source.item.byte_size
            or sha256(raw).hexdigest() != source.item.sha256
        ):
            raise GraphError("The original does not match its citation.")
        if monotonic() >= deadline:
            raise TransferError("reference_limit")
        return raw, source.item.sha256

    for result in results:
        run = runs.get(result["run_id"])
        operation = run["operation"]
        if operation not in methods:
            continue
        started = monotonic()
        deadline = started + remaining
        sources = _reference_sources(run, result, originals)
        if sources:
            parameters = run["parameters"]
            key = sha256(
                canonical_bytes([operation, run["inputs"], parameters])
            ).digest()
            if key not in verified:
                count += len(sources)
                size += sum(source.item.byte_size for source in sources)
                if count > MAX_REFERENCE_FILES or size > MAX_REFERENCE_BYTES:
                    raise TransferError("reference_limit")
                expected = methods[operation](
                    sources, parameters, read=read, report_progress=lambda _: None
                )
                verified[key] = sha256(canonical_bytes(expected)).digest()
            if sha256(canonical_bytes(result["data"])).digest() != verified[key]:
                raise GraphError("The reference check does not match its originals.")
        remaining -= monotonic() - started
        if remaining <= 0:
            raise TransferError("reference_limit")


def validate_files(graph, open_file):
    """Validate retained artifacts, orders and references after archive byte checks."""
    import base64
    from io import BytesIO

    from PIL import Image, UnidentifiedImageError

    from core.analysis.artifacts import MAX_ARTIFACT_BYTES, decode_artifact
    from document.analysis import references
    from document.analysis.transactions import has_order_history
    from document.travel_manifest import MAX_BYTES, parse

    records = graph["records"]
    for manifest in records.get("document.travelmanifest", ()):
        file_id = graph_file_id("document.documentevidence", manifest["document_id"])
        try:
            with open_file(file_id) as handle:
                rows = parse(handle.read(MAX_BYTES + 1))
        except ValidationError:
            raise GraphError("Unreadable travel manifest source.") from None
        if [row["cells"] for row in rows] != [row["cells"] for row in manifest["rows"]]:
            raise GraphError("Travel manifest rows differ from the retained CSV.")

    if "socialmedia.telegramreview" in records:
        with (
            records.validation_keys()
            if isinstance(records, DiskRecords)
            else nullcontext({}) as pending
        ):
            check_telegram_files(records, open_file, pending)
    artifacts = records.get(ARTIFACT, ())
    runs = records.get("core.analysisrun", ())
    extracts = any(run["operation"] == "native_text" for run in runs)
    receipts = any(run["operation"] == "bagit_receipt" for run in runs)
    flights = any(run["operation"] == "travel_history" for run in runs)
    reviews = any(
        r["operation"] in {"droid_report", "email_attachments", *references.OPERATIONS}
        for r in runs
    )
    if not artifacts and not (extracts or flights or reviews or receipts):
        return
    results = records.get("core.analysisresult", ())
    if not isinstance(records, DiskRecords):
        runs = {row["id"]: row for row in runs}
    if receipts:
        try:
            _check_receipts(records, runs, results, open_file)
        except GraphError, TransferError:
            raise
        except AnalysisError, AttributeError, KeyError, OSError, TypeError, ValueError:
            raise GraphError("Cannot verify the delivery receipt.") from None
    if flights:
        _check_flight_reports(records, runs, results, open_file)
    if extracts:
        replays = _OrderReplays()
        documents = records.get("document.documentevidence", {})
        if not isinstance(records, DiskRecords):
            documents = {row["id"]: row for row in documents}

        for result in results:
            run = runs.get(result["run_id"])
            if run["operation"] != "native_text":
                continue
            try:
                if has_order_history(result["data"].get("items", ())):
                    started = monotonic()
                    _check_order_report(run, result, documents, open_file, replays)
                    replays.seconds += monotonic() - started
                    if replays.seconds >= ORDER_REPLAY_SECONDS:
                        raise TransferError("order_limit")
            except GraphError, TransferError:
                raise
            except (
                AnalysisError,
                AttributeError,
                KeyError,
                OSError,
                TypeError,
                ValueError,
            ):
                raise GraphError("An app order report could not be verified.") from None
    if reviews:
        try:
            _check_reference_reports(records, runs, results, open_file)
        except GraphError, TransferError:
            raise
        except (
            AnalysisError,
            AttributeError,
            KeyError,
            OSError,
            TypeError,
            ValueError,
            ValidationError,
        ):
            raise GraphError("A reference check could not be verified.") from None

    if not artifacts:
        return
    if not isinstance(records, DiskRecords):
        results = {row["id"]: row for row in results}
    for artifact in artifacts:
        run = runs.get(results.get(artifact["result_id"])["run_id"])
        source_ids = {item["id"] for item in run["inputs"]}
        with open_file(artifact["file"]) as handle:
            raw = handle.read(MAX_ARTIFACT_BYTES + 1)
        image = artifact["kind"] == "image_preview"
        try:
            if not raw or len(raw) > MAX_ARTIFACT_BYTES:
                raise ValueError
            decode_artifact(
                {
                    "kind": artifact["kind"],
                    "content_type": "image/jpeg" if image else "application/json",
                    "data_base64": base64.b64encode(raw),
                    "source_id": artifact["source_id"],
                    "width": artifact["width"],
                    "height": artifact["height"],
                    "metadata": artifact["metadata"],
                },
                source_ids,
            )
            if image:
                with Image.open(BytesIO(raw), formats=["JPEG"]) as preview:
                    if preview.size != (artifact["width"], artifact["height"]):
                        raise ValueError
                    preview.verify()
        except AnalysisError, OSError, UnidentifiedImageError, ValueError:
            raise GraphError("A retained analysis artifact is invalid.") from None
