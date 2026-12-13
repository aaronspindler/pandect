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
from text.analysis.attributed_sources import (
    confirmed_writing_originals,
    writing_originals,
)
from text.analysis.writing_match import compare_writing
from text.analysis.writing_samples import sequence_messages, verify_writing_original
from text.writing_match_views import _references

SAMPLE = (
    "Before dawn our noisy kettle rattled on the kitchen table. A small brown "
    "wren peeked through the glass, and its reflection moved across the old "
    "painted ceiling above the stairs. We watched until breakfast."
)
ORIGINAL = (
    "There was frost upon the orchard path this morning. On the hillside "
    "we spotted fresh tracks beside a fallen branch. Later the rain softened "
    "the field and covered the bridge with glistening leaves until noon."
)


class WritingMatchViewTests(EvidenceViewTestMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.peer = Person.objects.create(case=cls.case, first_name="Case peer")
        cls.foreign = Person.objects.create(
            case=cls.other_case, first_name="Other sender"
        )

    def address(self, **query):
        return reverse("people:writing_match", args=[self.case.pk], query=query or None)

    def message(self, sender, *, body=ORIGINAL, title="Synthetic reference", case=None):
        case = case or self.case
        return TextMessageEvidence.objects.create(
            case=case,
            uploaded_by=case.owner,
            sender=sender,
            recipient=sender,
            title=title,
            body=body,
        )

    def test_checksum_verification_never_fetches_a_field_per_message(self):
        for _ in range(5):
            self.message(self.person)
        with self.assertNumQueries(1):
            _, _, coverage = _references(writing_originals(self.case), [self.person])
            self.assertEqual(coverage["sampled_messages"], 5)
        with self.assertNumQueries(1):
            rows = list(sequence_messages(confirmed_writing_originals(self.case), 2049))
            self.assertEqual(len(rows), 5)
            for row in rows:
                verify_writing_original(row, row.excerpt)
                self.assertEqual(row.sender, self.person)

    def test_compares_live_originals_without_saved_reports_and_returns_sources(self):
        self.login("editor")
        original = self.message(self.person)
        archived = self.message(self.peer)
        TextMessageEvidence.objects.filter(pk=archived.pk).update(
            is_archived=True,
            archive_changed_at=timezone.now(),
            archive_changed_by=self.users["owner"],
        )
        self.message(self.foreign, case=self.other_case)
        response = self.client.post(
            self.address(person=self.person.pk), {"sample": SAMPLE}
        )
        self.assertEqual(response.status_code, 200)
        result = response.context["result"]
        self.assertIsNone(result["leader"])
        self.assertEqual(len(result["rows"]), 1)
        row = response.context["focus_row"]
        self.assertEqual(
            (row["person"], row["messages"], row["rank"]), (self.person, 1, 1)
        )
        self.assertEqual(
            row["sources"],
            [{"id": original.pk, "title": original.title, "state": "used"}],
        )
        self.assertEqual(response.context["scope"]["total_people"], 2)
        self.assertEqual(response.context["scope"]["sender_count"], 1)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertNotContains(response, self.foreign.first_name)
        self.assertFalse(AnalysisRun.objects.exists())
        self.assertNotIn(SAMPLE, str(self.client.session.items()))

    def test_case_access_revocation_and_foreign_candidate_are_enforced(self):
        self.login("viewer")
        self.assertEqual(self.client.get(self.address()).status_code, 403)
        self.assertEqual(
            self.client.post(self.address(), {"sample": SAMPLE}).status_code, 403
        )
        self.login("outsider")
        self.assertEqual(self.client.get(self.address()).status_code, 404)
        self.login("editor")
        self.assertEqual(
            self.client.get(self.address(person=self.foreign.pk)).status_code, 404
        )
        self.assertEqual(
            self.client.get(self.address(person="malformed")).status_code, 404
        )
        self.assertEqual(self.client.get(self.address()).status_code, 200)
        forged = self.client.post(
            self.address(), {"sample": SAMPLE, "people": [self.foreign.pk]}
        )
        self.assertEqual(forged.status_code, 400)
        self.assertIsNone(forged.context["result"])

        def compare_and_revoke(sample, writing):
            CaseMembership.objects.filter(
                case=self.case, user=self.users["editor"]
            ).delete()
            return compare_writing(sample, writing)

        with patch(
            "text.writing_match_views.compare_writing", side_effect=compare_and_revoke
        ):
            self.assertEqual(
                self.client.post(self.address(), {"sample": SAMPLE}).status_code, 404
            )

    def test_bad_post_and_get_query_never_start_a_comparison(self):
        self.login("owner")
        with patch("text.writing_match_views.compare_writing") as compare:
            response = self.client.get(self.address(sample=SAMPLE))
            self.assertIsNone(response.context["result"])
            self.assertFalse(response.context["form"].is_bound)
            self.assertEqual(
                self.client.post(self.address(), {"sample": "a" * 8001}).status_code,
                400,
            )
            compare.assert_not_called()

    def test_reference_selection_bounds_and_integrity(self):
        self.login("owner")
        self.message(self.person, title="Older than selection")
        permitted = self.message(self.person, body="short text", title="Within limits")
        self.message(self.person, body="w" * 22, title="Too long")
        newest = self.message(self.person, body="more text", title="Most recent")
        with (
            patch("text.analysis.writing_samples.MAX_MESSAGES", 3),
            patch("text.analysis.writing_samples.MAX_MESSAGE_CHARS", 20),
            patch("text.analysis.writing_samples.MAX_PERSON_CHARS", 15),
        ):
            response = self.client.post(self.address(), {"sample": SAMPLE})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.context["scope"]["sampled_messages"], 1)
            self.assertEqual(response.context["scope"]["limited_people"], 1)
            self.assertEqual(response.context["scope"]["long_messages"], 1)
            excluded = response.context["result"]["excluded"][0]
            self.assertEqual(
                excluded["sources"],
                [{"id": newest.pk, "title": newest.title, "state": "used"}],
            )
        TextMessageEvidence.objects.filter(pk=permitted.pk).update(body="altered")
        response = self.client.post(self.address(), {"sample": SAMPLE})
        self.assertEqual(response.status_code, 400)
        self.assertIsNone(response.context["result"])
        self.assertIn(
            "could not be verified", str(response.context["form"].non_field_errors())
        )

    def test_large_case_requires_explicit_choice_and_focus_survives_filtered_list(self):
        self.login("owner")
        extra = Person.objects.create(
            case=self.case, first_name="Third", last_name="Person"
        )
        for person in (self.person, self.peer, extra):
            self.message(person)
        with (
            patch("text.analysis.writing_samples.MAX_PEOPLE", 2),
            patch("text.analysis.writing_samples.MAX_CHOICES", 2),
        ):
            url = self.address(person=extra.pk)
            initial = self.client.get(url)
            self.assertTrue(initial.context["roster_filter_needed"])
            self.assertTrue(initial.context["choices_limited"])
            self.assertIn(
                extra.pk, dict(initial.context["form"].fields["people"].choices)
            )
            self.assertEqual(self.client.post(url, {"sample": SAMPLE}).status_code, 400)
            filtered = self.client.post(
                url,
                {
                    "action": "filter",
                    "names": "Synthetic",
                    "people": [extra.pk],
                    "sample": SAMPLE,
                },
            )
            self.assertEqual(filtered.status_code, 200)
            self.assertIsNone(filtered.context["result"])
            self.assertEqual(filtered.context["form"]["sample"].value(), SAMPLE)
            self.assertEqual(
                filtered.context["form"]["people"].value(), [str(extra.pk)]
            )
            self.assertIn(
                self.person.pk, dict(filtered.context["form"].fields["people"].choices)
            )
            self.assertNotIn("?", filtered.request["PATH_INFO"])
            self.assertFalse(filtered.context["choices_limited"])
            response = self.client.post(
                url,
                {
                    "sample": SAMPLE,
                    "names": "synthetic",
                    "people": [self.person.pk, extra.pk],
                },
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.context["scope"]["selected_count"], 2)
            self.assertEqual(response.context["focus_row"]["person"], extra)
            only_one = self.client.post(url, {"sample": SAMPLE, "people": [extra.pk]})
            self.assertEqual(only_one.status_code, 400)
            omitted_focus = self.client.post(
                url,
                {
                    "sample": SAMPLE,
                    "names": "Case peer",
                    "people": [self.peer.pk, self.person.pk],
                },
            )
            self.assertEqual(omitted_focus.status_code, 400)
            self.assertIsNone(omitted_focus.context["result"])

    def test_reference_conversation_keys_agree_across_senders_and_imports(self):
        self.login("owner")
        bodies = {}
        for sender, recipient in [(self.person, self.peer), (self.peer, self.person)]:
            message = TextMessageEvidence.objects.create(
                case=self.case,
                uploaded_by=self.users["owner"],
                sender=sender,
                recipient=recipient,
                title="Retained direct",
                body=f"Direct from {sender}",
            )
            bodies[message.body] = ("pair", *sorted((sender.pk, recipient.pk)))
        for index, sender in enumerate((self.person, self.peer, self.person)):
            thread = "same native thread" if index < 2 else ""
            body = f"Group message {index}"
            raw = body.encode()
            document = DocumentEvidence.objects.create(
                case=self.case,
                uploaded_by=self.users["owner"],
                title="Group export",
                file=SimpleUploadedFile("group.csv", raw),
            )
            message = TextMessageEvidence.objects.create(
                case=self.case,
                uploaded_by=self.users["owner"],
                sender=sender,
                group_source=document,
                title="Retained group",
                body=body,
            )
            CommunicationContext.objects.create(
                case=self.case,
                message=message,
                source_document=document,
                source_sha256=document.sha256,
                source_row=1,
                source_start=0,
                source_end=len(raw),
                parser_version="imessage-csv-v1",
                timezone="UTC",
                raw_sender=str(sender),
                native_thread_id=thread,
            )
            bodies[body] = ("group", thread) if thread else None
        with patch(
            "text.writing_match_views.compare_writing", wraps=compare_writing
        ) as comparison:
            self.assertEqual(
                self.client.post(self.address(), {"sample": SAMPLE}).status_code, 200
            )
            received = comparison.call_args.args[1]
        self.assertEqual(
            {body: key for messages in received.values() for key, body in messages},
            bodies,
        )
