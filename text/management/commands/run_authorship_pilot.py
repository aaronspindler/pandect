"""Run a read-only writing pilot from explicit investigator-confirmed originals."""

import json
import sys
from argparse import ArgumentTypeError
from pathlib import Path
from uuid import UUID

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db.models.functions import Length
from django.http import Http404

from cases.permissions import get_case_for_verified_user
from core.evidence.source_clocks import attach_message_dates
from people.models import Person
from text.analysis.attributed_sources import (
    check_writing_case_revision,
    confirmed_writing_originals,
)
from text.analysis.authorship_pilot import DEFAULT_COUNTS, run_pilot
from text.analysis.writer_sequence import SequenceMessage
from text.writer_sequence_views import _message_rows
from text.writing_match_views import (
    MAX_MESSAGE_CHARS,
    verify_writing_original,
    writing_conversation,
)

MAX_MANIFEST_BYTES = 128_000
MAX_MESSAGES = 500
MAX_WRITER_CHARS = 256_000


def _count(value):
    if value == "all":
        return value
    try:
        count = int(value)
    except TypeError, ValueError:
        count = 0
    if not 1 <= count <= MAX_MESSAGES:
        raise ArgumentTypeError(
            f"Use a message count from 1 to {MAX_MESSAGES}, or all."
        )
    return count


def _manifest(path):
    try:
        if path == "-":
            data = sys.stdin.buffer.read(MAX_MANIFEST_BYTES + 1)
        else:
            with Path(path).open("rb") as source:
                data = source.read(MAX_MANIFEST_BYTES + 1)
    except OSError as error:
        raise CommandError("The pilot manifest could not be read.") from error
    if len(data) > MAX_MANIFEST_BYTES:
        raise CommandError("The pilot manifest is too large.")
    try:
        value = json.loads(data)
        if not isinstance(value, dict) or set(value) != {"writers"}:
            raise ValueError
        writers = value["writers"]
        if not isinstance(writers, list) or len(writers) != 2:
            raise ValueError
        labels = []
        selections = []
        for writer in writers:
            if not isinstance(writer, dict) or set(writer) != {
                "person_id",
                "message_ids",
            }:
                raise ValueError
            messages = writer["message_ids"]
            if not isinstance(messages, list) or not 1 <= len(messages) <= MAX_MESSAGES:
                raise ValueError
            labels.append(UUID(writer["person_id"]))
            selections.append([UUID(message) for message in messages])
        all_ids = [message for selection in selections for message in selection]
        if labels[0] == labels[1] or len(set(all_ids)) != len(all_ids):
            raise ValueError
    except (AttributeError, RecursionError, TypeError, ValueError) as error:
        raise CommandError(
            "Supply two distinct writers with distinct message UUIDs, "
            f"up to {MAX_MESSAGES} per writer."
        ) from error
    return labels, selections


def _case_for_pilot(actor_id, case_id):
    try:
        return get_case_for_verified_user(actor_id, case_id, edit=True)
    except (Http404, PermissionDenied) as error:
        raise CommandError(
            "An active, verified case owner or editor is required."
        ) from error


def _read_histories(case, labels, selections):
    people = Person.objects.filter(case=case, pk__in=labels)
    if people.count() != len(labels):
        raise CommandError("Choose two writers in this case.")
    sources = confirmed_writing_originals(case)
    assignment = {
        pk: index for index, identifiers in enumerate(selections) for pk in identifiers
    }
    sources = sources.filter(pk__in=assignment)
    # Verify total size before loading any complete message text.
    lengths = list(
        sources.annotate(body_length=Length("body")).values_list("pk", "body_length")
    )
    if len(lengths) != len(assignment):
        raise CommandError("One or more selected originals are unavailable.")
    if any(length > MAX_MESSAGE_CHARS for _, length in lengths):
        raise CommandError(
            f"A selected original exceeds {MAX_MESSAGE_CHARS:,} characters."
        )
    totals = [0, 0]
    for pk, length in lengths:
        totals[assignment[pk]] += length
    if max(totals) > MAX_WRITER_CHARS:
        raise CommandError(f"Limit each writer to {MAX_WRITER_CHARS:,} characters.")

    originals = list(_message_rows(sources, MAX_MESSAGE_CHARS + 1))
    if len(originals) != len(assignment):
        raise CommandError("One or more selected originals are unavailable.")
    attach_message_dates(case, originals)
    names = {
        part for person in people for part in (person.first_name, person.last_name)
    }
    histories = [[], []]
    for row in originals:
        if len(row.excerpt) > MAX_MESSAGE_CHARS:
            raise CommandError(
                f"A selected original exceeds {MAX_MESSAGE_CHARS:,} characters."
            )
        verify_writing_original(row, row.excerpt)
        for person in (row.sender, row.recipient):
            if person is not None:
                names.update((person.first_name, person.last_name))
        histories[assignment[row.pk]].append(
            SequenceMessage(
                row.excerpt,
                writing_conversation(row),
                None if row.date_only else row.occurred_at,
            )
        )
    return histories, names


class Command(BaseCommand):
    help = "Run the local two-writer pilot with explicitly confirmed message UUIDs."

    def add_arguments(self, parser):
        parser.add_argument("--case", dest="case_id", required=True, type=UUID)
        parser.add_argument("--actor", dest="actor_id", required=True, type=UUID)
        parser.add_argument(
            "--manifest", required=True, help="JSON file or - for stdin"
        )
        parser.add_argument("--counts", nargs="+", type=_count, default=DEFAULT_COUNTS)

    def handle(self, *, case_id, actor_id, manifest, counts, **options):
        case = _case_for_pilot(actor_id, case_id)
        labels, selections = _manifest(manifest)
        if not counts or len(counts) > 12 or len(set(counts)) != len(counts):
            raise CommandError("Choose up to 12 distinct message counts.")
        try:
            histories, names = _read_histories(case, labels, selections)
            report = run_pilot(histories, names=names, counts=counts)
        except ValidationError as error:
            raise CommandError(
                "A selected writing original could not be verified."
            ) from error
        current = _case_for_pilot(actor_id, case_id)
        try:
            check_writing_case_revision(case, current)
        except ValidationError as error:
            raise CommandError(
                "The case changed during the pilot. Review the selection and rerun."
            ) from error
        self.stdout.write(json.dumps(report, sort_keys=True, indent=2))
