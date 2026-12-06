from datetime import UTC, datetime
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from cases.models import CaseMembership
from core.models import AnalysisRun
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from people.models import Person
from phone.models import CommunicationContext, TextMessageEvidence
from text.analysis.writer_sequence import compare_sequence
from text.tests.test_writer_sequence import CHAT, confirmed, sequence


class WriterSequenceViewTests(EvidenceViewTestMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.jordan = Person.objects.create(case=cls.case, first_name="Jordan")
        cls.foreign_writer = Person.objects.create(
            case=cls.other_case, first_name="Outside Writer"
        )

    def setUp(self):
        super().setUp()
        self.login("editor")
        self.url = reverse("people:writer_sequence", args=[self.case.pk])
        self.apricot = self.message("Apricot", "The apricot trees are ready to bloom.")
        self.birch = self.message("Birch", "We spotted a silver birch beside the lake.")
        self.lines = ["The leaves are turning yellow.", "Shall we bring the camera?"]
        self.data = {
            "first_writer": self.person.pk,
            "second_writer": self.jordan.pk,
            f"role_{self.apricot.pk}": "first",
            f"role_{self.birch.pk}": "second",
            "sample": "\n".join(self.lines),
            "confirmed": "on",
            "action": "compare",
        }

    def message(self, title, body, *, sender=None, recipient=None, case=None):
        case = case or self.case
        return TextMessageEvidence.objects.create(
            case=case,
            uploaded_by=case.owner,
            title=title,
            body=body,
            sender=sender or self.person,
            recipient=recipient or self.jordan,
            occurred_at=datetime(2026, 8, 1, 12, tzinfo=UTC),
        )

    def test_paste_keeps_boundaries_and_explicit_writers_separate_from_senders(self):
        with patch(
            "text.writer_sequence_views.compare_sequence", wraps=compare_sequence
        ) as compare:
            response = self.client.post(self.url, self.data)
        self.assertEqual(response.status_code, 200)
        query, refs, conversation = compare.call_args.args
        self.assertIsNone(conversation)
        self.assertEqual([message.body for message in query], self.lines)
        self.assertEqual([m.body for m in refs[self.person.pk]], [self.apricot.body])
        self.assertEqual([m.body for m in refs[self.jordan.pk]], [self.birch.body])
        self.assertEqual(self.birch.sender, self.person)
        self.assertContains(response, "Inconclusive")
        self.assertIn("no-store", response["Cache-Control"])
        self.assertNotIn(self.lines[0], str(self.client.session.items()))
        self.assertFalse(AnalysisRun.objects.exists())

    def test_original_sequence_and_pasted_anchor_resolve_same_case_conversation(self):
        first = self.message("An oak", self.lines[0])
        second = self.message(
            "An elm", self.lines[1], sender=self.jordan, recipient=self.person
        )
        selected = self.data | {
            "sample": "",
            f"role_{first.pk}": "disputed",
            f"role_{second.pk}": "disputed",
        }
        with patch(
            "text.writer_sequence_views.compare_sequence", wraps=compare_sequence
        ) as compare:
            for data in (selected, self.data | {"context_message": first.pk}):
                self.assertEqual(self.client.post(self.url, data).status_code, 200)
            originals, _, conversation = compare.call_args_list[0].args
            self.assertCountEqual([m.body for m in originals], self.lines)
            self.assertIsNotNone(conversation)
            self.assertEqual(compare.call_args_list[1].args[2], conversation)
            self.assertTrue(all(m.conversation == conversation for m in originals))

    def test_same_sequence_gets_one_supported_or_descriptive_result_by_origin(self):
        data = {
            "first_writer": self.person.pk,
            "second_writer": self.jordan.pk,
            "confirmed": "on",
            "action": "compare",
            "sample": "\n".join(m.body for m in sequence(100, capitals=False)),
        }
        third = Person.objects.create(case=self.case, first_name="Another recipient")
        for writer, examples in confirmed().items():
            for i, example in enumerate(examples):
                msg = TextMessageEvidence.objects.create(
                    case=self.case,
                    uploaded_by=self.case.owner,
                    title=f"Confirmed {writer} example {i}",
                    body=example.body,
                    sender=self.person,
                    recipient=self.jordan if example.conversation == CHAT else third,
                    occurred_at=example.occurred_at,
                )
                data[f"role_{msg.pk}"] = "first" if writer == "Alex" else "second"
        # The original supplies only the paste's conversation, not extra writing.
        known = self.client.post(self.url, data | {"context_message": self.apricot.pk})
        self.assertContains(known, "Favors Jordan in this conversation")
        result = known.context["result"]
        self.assertEqual(result["message_count"], 2)
        self.assertEqual(
            [(r["as_strong"], r["trials"]) for r in result["rows"]], [(0, 4), (4, 4)]
        )
        other = self.message("Different chat", "Conversation anchor.", recipient=third)
        for anchor in ("", other.pk):
            with self.subTest(anchor=anchor):
                response = self.client.post(
                    self.url, data | {"context_message": anchor}
                )
                self.assertContains(
                    response, "Closer to Jordan · confidence undetermined"
                )
                self.assertEqual(response.context["result"]["rows"][1]["trials"], 0)

    def test_invalid_or_ambiguous_inputs_never_reach_scorer(self):
        foreign = self.message(
            "Outside material",
            "Other case only.",
            case=self.other_case,
            sender=self.foreign_writer,
            recipient=self.foreign_writer,
        )
        different = self.message(
            "Separate thread", "Other thread.", recipient=self.person
        )
        disputed = self.message("Disputed original", "A candidate message.")
        wrong_context = {
            "sample": "",
            f"role_{disputed.pk}": "disputed",
            "context_message": different.pk,
        }
        with patch("text.writer_sequence_views.compare_sequence") as compare:
            for invalid in (
                {"second_writer": self.person.pk},
                {"second_writer": self.foreign_writer.pk},
                {"confirmed": ""},
                {f"role_{self.birch.pk}": ""},
                {f"role_{foreign.pk}": "first"},
                {"context_message": foreign.pk},
                {f"role_{self.apricot.pk}": ["first", "second"]},
                {f"role_{disputed.pk}": "disputed"},
                wrong_context,
                {"sample": "x" * 8001},
            ):
                with self.subTest(invalid=invalid):
                    response = self.client.post(self.url, self.data | invalid)
                    self.assertEqual(response.status_code, 400)
                    self.assertIsNone(response.context["result"])
                    self.assertNotContains(response, foreign.title, status_code=400)
            compare.assert_not_called()

    def test_checksum_and_archive_are_checked_on_every_assignment(self):
        TextMessageEvidence.objects.filter(pk=self.birch.pk).update(
            body="Changed bytes."
        )
        with patch("text.writer_sequence_views.compare_sequence") as compare:
            self.assertEqual(self.client.post(self.url, self.data).status_code, 400)
            TextMessageEvidence.objects.filter(pk=self.birch.pk).update(
                body=self.birch.body,
                is_archived=True,
                archive_changed_at=timezone.now(),
                archive_changed_by=self.users["owner"],
            )
            self.assertEqual(self.client.post(self.url, self.data).status_code, 400)
            compare.assert_not_called()

    def test_date_only_reference_has_no_time_for_validation(self):
        raw = b"2026-08-01"
        doc = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.case.owner,
            title="Source",
            file=SimpleUploadedFile("calendar.csv", raw),
        )
        CommunicationContext.objects.create(
            case=self.case,
            message=self.birch,
            source_document=doc,
            source_sha256=doc.sha256,
            source_row=2,
            source_start=0,
            source_end=len(raw),
            parser_version="imessage-csv-v1",
            timezone="UTC",
            raw_sender="Reported sender",
            raw_timestamp=raw.decode(),
        )
        with patch(
            "text.writer_sequence_views.compare_sequence", wraps=compare_sequence
        ) as compare:
            response = self.client.post(self.url, self.data)
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(compare.call_args.args[1][self.jordan.pk][0].occurred_at)

    def test_roles_and_permission_loss_during_scoring(self):
        for role, status in (("viewer", 403), ("outsider", 404)):
            self.login(role)
            self.assertEqual(self.client.get(self.url).status_code, status)
            self.assertEqual(self.client.post(self.url, self.data).status_code, status)
        self.login("owner")
        self.assertEqual(self.client.get(self.url).status_code, 200)
        self.login("editor")

        def revoke(*args):
            CaseMembership.objects.filter(
                case=self.case, user=self.users["editor"]
            ).delete()
            return compare_sequence(*args)

        with patch("text.writer_sequence_views.compare_sequence", side_effect=revoke):
            self.assertEqual(self.client.post(self.url, self.data).status_code, 404)
