"""Page retained fields and resolve only explicit record references on those pages."""

import hashlib
import json
import re
from functools import cached_property
from urllib.parse import urlencode

from django.core.paginator import Paginator

from document.models import DocumentEvidence
from people.models import Person
from vehicle.models import Vehicle

UUID = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I
)
INTERNAL = {
    "source_id",
    "source_ids",
    "source_document_id",
    "source_sha256",
    "source_context",
    "url",
    "parser_version",
    "extraction_ranges",
    "derived_result_id",
    "import_message",
    "contributing_source_ids",
    "automatic_batch",
    "automatic_followup",
    "import_run_id",
    "batch_id",
}
TECHNICAL = {
    "parser",
    "method",
    "input sha-256",
    "input_sha256",
    "audio sha-256",
    "record sha-256",
}


MAX_DEPTH = 5
MAX_REFERENCES = 2000
EXAMPLE_FIELDS = {"excerpt", "text", "start", "end"}
PERSON_FIELDS = {
    "sender_id",
    "recipient_id",
    "person_id",
    "counts_by_sender_id",
    "apparent_session_initiations_by_sender",
    "participant_filter",
    "other_participant_filter",
}
REFERENCE_FIELDS = {
    "sender_id",
    "recipient_id",
    "person_id",
    "vehicle_id",
    "subject",
    "subject_association",
    "claimed_subject",
    "claimed_subjects",
    "observation_subject",
    "subject_a",
    "subject_b",
    "group_a",
    "group_b",
    "break_before",
    "join_before",
    "source_order",
    "participant_filter",
    "other_participant_filter",
}

REFERENCE_KEYS = {
    "counts_by_sender_id",
    "apparent_session_initiations_by_sender",
    "subjects",
    "contexts",
    "source_contexts",
    "exclusions",
}
REFERENCE_VALUES = {"sender_map", "recipient_map"}


def measurement_key(key):
    raw = str(key).lower()
    normalized = raw.replace(" ", "_")
    return None if normalized in INTERNAL or raw in TECHNICAL else normalized


class ValuePages:
    """Keep the retained value and path hashes stable for independent page links."""

    def __init__(self, values, query):
        self.values = values
        self.query = query if query is not None else {}

    @cached_property
    def root(self):
        return hashlib.sha256(
            json.dumps(self.values, default=str, sort_keys=True).encode()
        ).hexdigest()[:12]

    def page(self, collection, path, *, with_links=True):
        paginator = Paginator(collection, 200)
        # The name lookup needs a slice, without building navigation links
        # or hashing a large value unless the user requested a value page.
        if paginator.num_pages == 1 or (
            not with_links and not any(key.startswith("values_") for key in self.query)
        ):
            return paginator.page(1), None
        key = (
            "values_"
            + self.root
            + "_"
            + hashlib.sha256(str(path).encode()).hexdigest()[:8]
        )
        page = paginator.get_page(self.query.get(key))
        if not with_links:
            return page, None
        links = {"page": page, "anchor": key}
        for name, number in (
            (
                "previous",
                page.previous_page_number() if page.has_previous() else None,
            ),
            ("next", page.next_page_number() if page.has_next() else None),
        ):
            if number is not None:
                params = self.query.copy()
                params[key] = number
                links[name] = (
                    "?"
                    + (
                        params.urlencode()
                        if hasattr(params, "urlencode")
                        else urlencode(params)
                    )
                    + "#"
                    + key
                )
        return page, links

    def references(self, mapping, *, parent=None, depth=0, path=()):
        fields, _ = self.page(list(mapping.items()), path, with_links=False)
        for key, value in fields:
            if key == "import_message" and isinstance(value, dict) and not depth:
                # The message import presenter promotes these two participants.
                for role in ("sender_id", "recipient_id"):
                    yield role, value.get(role)
            field = measurement_key(key)
            if field is None:
                continue
            if parent in REFERENCE_KEYS:
                yield parent, key
            if depth >= MAX_DEPTH:
                continue
            reference = field in REFERENCE_FIELDS or parent in REFERENCE_VALUES
            if isinstance(value, dict):
                yield from self.references(
                    value, parent=field, depth=depth + 1, path=(*path, key)
                )
            elif isinstance(value, list):
                entries, _ = self.page(value, (*path, key), with_links=False)
                for index, entry in enumerate(entries, start=entries.start_index()):
                    if isinstance(entry, dict):
                        yield from self.references(
                            {k: v for k, v in entry.items() if k not in EXAMPLE_FIELDS},
                            depth=depth + 1,
                            path=(*path, key, index),
                        )
                    elif reference or field == "native_thread_references":
                        yield field, entry
            elif reference:
                yield field, value


def measurement_names(data, *, case, sources, query):
    names = {}
    for source in sources:
        names[str(source.id)] = source.item.title
        names[str(source.item.pk)] = source.item.title
    people, vehicles, documents = set(), set(), set()
    for values in data if isinstance(data, list) else (data,):
        pages = ValuePages(values, query)
        for field, value in pages.references(values):
            if not isinstance(value, str) or value in names:
                continue
            if field == "native_thread_references":
                document, sep, _ = value.partition(":")
                if len(documents) < MAX_REFERENCES and sep and UUID.fullmatch(document):
                    documents.add(document)
            else:
                kind, _, identifier = value.rpartition(":")
                if not UUID.fullmatch(identifier):
                    continue
                if len(people) < MAX_REFERENCES and (
                    kind == "person" or not kind and field != "vehicle_id"
                ):
                    people.add(identifier)
                if len(vehicles) < MAX_REFERENCES and (
                    kind == "vehicle" or not kind and field not in PERSON_FIELDS
                ):
                    vehicles.add(identifier)
    for person in Person.objects.filter(case=case, pk__in=people).only(
        "first_name", "last_name", "email", "phone_number"
    ):
        names[str(person.pk)] = names[f"person:{person.pk}"] = str(person)
    for vehicle in Vehicle.objects.filter(case=case, pk__in=vehicles).only(
        "make", "model", "year", "license_plate", "vin"
    ):
        names[str(vehicle.pk)] = names[f"vehicle:{vehicle.pk}"] = str(vehicle)
    if not documents:
        return names, {}
    exports = DocumentEvidence.objects.filter(
        case=case,
        pk__in=documents,
        communication_contexts__case=case,
        communication_contexts__message_id__in=[
            source.item.pk for source in sources if source.kind == "text-message"
        ],
    ).distinct()
    return names, {str(pk): title for pk, title in exports.values_list("pk", "title")}
