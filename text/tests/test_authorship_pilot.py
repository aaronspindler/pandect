import json
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase as UnitTestCase
from unittest.mock import patch
from uuid import uuid4

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from cases.models import CaseMembership
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from people.models import Person
from phone.models import CommunicationContext, TextMessageEvidence
from text.analysis.authorship_pilot import (
    _folds,
    _mask,
    _ngrams,
    _prepared,
    _select,
    run_pilot,
)
from text.tests.test_writer_sequence import sequence


def histories():
    first = [
        m
        for seed in range(4)
        for m in sequence(seed, day=seed, chat=f"Thread {seed % 2}")
    ]
    second = [
        m
        for day in range(5)
        for m in sequence(10 + day, capitals=False, day=day, chat="Thread 2")
    ]
    return [first, second]


class AuthorshipPilotTests(UnitTestCase):
    def test_message_selection_uses_the_same_lower_middle_and_spread_as_preview(self):
        self.assertEqual(_select(list(range(8)), 1), [3])
        self.assertEqual(_select(list(range(8)), 4), [0, 2, 4, 7])

    def test_folds_isolate_whole_conversations_and_nonoverlapping_periods(self):
        measured = _prepared(histories(), ())
        for kind, sample, refs in _folds(measured, 0):
            self.assertEqual(kind, "across_conversations")
            self.assertEqual(len({m.original.conversation for m in sample}), 1)
            for history in refs:
                self.assertTrue(
                    all(
                        m.original.conversation != sample[0].original.conversation
                        for m in history
                    )
                )
        for kind, sample, refs in _folds(measured, 1):
            self.assertEqual(kind, "within_conversation")
            self.assertTrue(
                all(
                    m.original.occurred_at < sample[0].original.occurred_at
                    for m in refs[1]
                )
            )

    def test_deterministic_aggregate_and_insufficient_coverage(self):
        messages = histories()
        counts = (2, 50, "all")
        report = run_pilot(messages, counts=counts)
        self.assertEqual(report, run_pilot(messages, counts=counts))
        self.assertEqual(report["writers"][0]["across_conversation_folds"], 2)
        self.assertEqual(report["writers"][1]["within_conversation_folds"], 4)
        for row in report["rows"]:
            present, absent = row["author_present"], row["author_absent"]
            if row["selected_count"] == 50:
                self.assertEqual(present["eligible"], 0)
                self.assertEqual(present["insufficient_sample"], row["folds"])
            elif row["method"] == "writing_habits":
                self.assertEqual(present["correct_leads"], row["folds"])
                self.assertEqual(absent["wrong_leads"], 0)
        self.assertNotIn("Thread 0", json.dumps(report))

    def test_withheld_author_can_still_produce_a_false_lead(self):
        first, _ = histories()
        same_habits = [
            m for day in range(5) for m in sequence(10 + day, day=day, chat="Thread 2")
        ]
        report = run_pilot([first, same_habits], counts=(2,))
        for row in report["rows"]:
            if row["method"] == "writing_habits":
                self.assertEqual(row["author_present"]["inconclusive"], row["folds"])
                self.assertEqual(row["author_absent"]["wrong_leads"], row["folds"])

    def test_both_methods_drop_duplicates_and_ngrams_drop_topic_identifiers(self):
        first, second = histories()
        self.assertEqual(
            len(_prepared([first + [first[0]], second], ())[0]), len(first) - 1
        )
        mask = _mask(("Morgan",))
        counts = _ngrams(
            'Morgan, stop there 12235. "Private quote" https://example.org', mask
        )
        self.assertIn("ther", counts)
        for fragment in ("Morg", "1223", "Priv", "exam"):
            self.assertNotIn(fragment, counts)


class RunAuthorshipPilotCommandTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.other = Person.objects.create(case=self.case, first_name="Second")
        self.recipient = Person.objects.create(case=self.case, first_name="Recipient")
        self.messages = [
            TextMessageEvidence.objects.create(
                case=self.case,
                title="Confirmed writing",
                body=record.body,
                sender=self.person,
                recipient=self.recipient,
                uploaded_by=self.users["owner"],
                occurred_at=record.occurred_at,
            )
            for record in histories()[0][:2]
        ]

    def run_command(self, writers, actor="editor"):
        result = StringIO()
        with TemporaryDirectory() as directory:
            path = Path(directory) / "manifest.json"
            path.write_text(json.dumps({"writers": writers}), encoding="utf-8")
            call_command(
                "run_authorship_pilot",
                "--case",
                str(self.case.pk),
                "--actor",
                str(self.users[actor].pk),
                "--manifest",
                str(path),
                stdout=result,
            )
        return result.getvalue()

    def writer_rows(self):
        return [
            {"person_id": str(person.pk), "message_ids": [str(message.pk)]}
            for person, message in zip(
                (self.person, self.other), self.messages, strict=True
            )
        ]

    def test_reuses_explicit_labels_and_checks_again_after_running(self):
        def lose_access(_histories, **kwargs):
            CaseMembership.objects.filter(
                case=self.case, user=self.users["editor"]
            ).delete()
            return {}

        with patch("text.management.commands.run_authorship_pilot.run_pilot") as pilot:
            pilot.return_value = {"status": "synthetic"}
            self.assertEqual(
                json.loads(self.run_command(self.writer_rows())),
                {"status": "synthetic"},
            )
            histories_arg = pilot.call_args.args[0]
            self.assertEqual(
                [row[0].body for row in histories_arg], [m.body for m in self.messages]
            )
            self.assertEqual(self.messages[1].sender_id, self.person.pk)
            pilot.side_effect = lose_access
            with self.assertRaisesMessage(
                CommandError, "case owner or editor is required"
            ):
                self.run_command(self.writer_rows())

    def test_rejects_unavailable_cross_case_originals_and_viewers(self):
        with self.assertRaisesMessage(CommandError, "case owner or editor is required"):
            self.run_command(self.writer_rows(), actor="viewer")
        out_of_scope = Person.objects.create(case=self.other_case, first_name="Outside")
        foreign = TextMessageEvidence.objects.create(
            case=self.other_case,
            title="Out of scope",
            body="This text belongs to another case.",
            sender=out_of_scope,
            recipient=out_of_scope,
            uploaded_by=self.users["outsider"],
        )
        for unavailable in (foreign.pk, uuid4()):
            with self.subTest(kind=unavailable == foreign.pk):
                writers = self.writer_rows()
                writers[1]["message_ids"] = [str(unavailable)]
                with self.assertRaisesMessage(
                    CommandError, "originals are unavailable"
                ):
                    self.run_command(writers)

    def test_native_thread_differences_keep_the_same_direct_conversation(self):
        export = DocumentEvidence.objects.create(
            case=self.case,
            title="Synthetic export",
            file=SimpleUploadedFile("sample.csv", b"Retained transcript"),
            uploaded_by=self.case.owner,
        )
        for index, message in enumerate(self.messages, start=1):
            CommunicationContext.objects.create(
                message=message,
                case=self.case,
                source_document=export,
                source_sha256=export.sha256,
                source_row=index,
                source_start=0,
                source_end=1,
                parser_version="synthetic-export",
                timezone="UTC",
                raw_sender="Recorded sender",
                native_thread_id=f"thread-{index}",
            )
        with patch(
            "text.management.commands.run_authorship_pilot.run_pilot", return_value={}
        ) as pilot:
            self.run_command(self.writer_rows())
        first, second = pilot.call_args.args[0]
        self.assertIsNotNone(first[0].conversation)
        self.assertEqual(first[0].conversation, second[0].conversation)
