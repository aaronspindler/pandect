from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

from django.test import TestCase

from core.tests.testing import EvidenceTestMixin
from document.models import DocumentEvidence
from people.models import Person
from phone.analysis.lead_candidates import select_message_lead_sources
from phone.models import CommunicationContext, TextMessageEvidence


class MessageLeadCandidateTests(EvidenceTestMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.jordan = Person.objects.create(case=cls.case, first_name="Jordan")
        cls.sam = Person.objects.create(case=cls.case, first_name="Sam")

    def message(self, recipient, body, moment, **values):
        return self.create_evidence(
            TextMessageEvidence,
            recipient=recipient,
            body=body,
            occurred_at=moment,
            **values,
        )

    def selected(self, focus):
        choices, parameters = select_message_lead_sources(self.case, focus)
        self.assertEqual(choices[0], {"kind": "text-message", "id": str(focus.pk)})
        self.assertEqual(parameters["focus_message"], str(focus.pk))
        return {r["id"] for r in choices[1:]}, parameters["lead_coverage"]

    def test_late_arriving_earlier_account_finds_shared_period_across_conversations(
        self,
    ):
        monday = datetime(2026, 11, 2, 18, tzinfo=UTC)
        later = self.message(
            self.sam,
            "I was at the office on Monday at six.",
            monday + timedelta(days=3),
        )
        # Closer send dates alone cannot exhaust the independent period search.
        for i in range(16):
            self.message(
                self.sam, f"The receipt number is Q-{i}.", monday + timedelta(days=1)
            )
        focus = self.message(self.jordan, "I was home at six on Monday.", monday)
        ids, coverage = self.selected(focus)
        self.assertIn(str(later.pk), ids)
        self.assertGreaterEqual(coverage["period_comparisons"], 1)
        self.assertNotIn(str(focus.pk), self.selected(later)[0])

    def test_nearby_accounts_and_conversation_context_have_separate_eligibility(self):
        moment = datetime(2026, 1, 14, 12, tzinfo=UTC)
        peer = self.message(self.sam, "I haven't left.", moment - timedelta(minutes=10))
        context = self.message(
            self.person, "Are you there?", moment, sender=self.jordan
        )
        other_sender = self.message(
            self.sam, "I'm already there.", moment, sender=self.jordan
        )
        focus = self.message(self.jordan, "I just arrived.", moment)
        ids, coverage = self.selected(focus)
        self.assertEqual(ids, {str(peer.pk), str(context.pk)})
        self.assertNotIn(str(other_sender.pk), ids)
        self.assertEqual(coverage["context_messages"], 1)
        self.assertEqual(coverage["nearby_comparisons"], 1)
        self.assertFalse(coverage["limited"])

    def test_relative_date_matches_in_both_retention_orders(self):
        monday = datetime(2026, 11, 2, 18, tzinfo=UTC)
        statements = (
            (self.sam, "I was at the office yesterday.", monday + timedelta(days=1)),
            (self.jordan, "I am at home.", monday),
        )
        for order in (statements, tuple(reversed(statements))):
            with self.subTest(order=order):
                first, focus = [self.message(*statement) for statement in order]
                self.assertIn(str(first.pk), self.selected(focus)[0])
                TextMessageEvidence.objects.filter(pk__in=[first.pk, focus.pk]).delete()

    @patch("phone.analysis.lead_candidates.REFERENCE_CANDIDATE_LIMIT", 2)
    def test_period_lookup_caps_the_population_before_reading_body_cues(self):
        moment = datetime(2026, 11, 2, 18, tzinfo=UTC)
        self.message(self.sam, "On Monday I was at the office.", moment)
        for body in ("The invoice is ready.", "Thanks for sending it."):
            self.message(self.sam, body, moment + timedelta(days=1))
        focus = self.message(
            self.jordan, "I was home on Monday.", moment + timedelta(days=2)
        )
        ids, coverage = self.selected(focus)
        self.assertFalse(ids)
        self.assertTrue(coverage["limited"])

    @patch("phone.analysis.lead_candidates.REFERENCE_CANDIDATE_LIMIT", 2)
    def test_image_only_messages_do_not_use_up_the_period_budget(self):
        monday = datetime(2026, 11, 2, 18, tzinfo=UTC)
        peer = self.message(self.sam, "On Monday I was at the office.", monday)
        TextMessageEvidence.objects.bulk_create(
            [
                TextMessageEvidence(
                    case=self.case,
                    uploaded_by=self.owner,
                    sender=self.person,
                    recipient=self.sam,
                    title="Synthetic image-only message",
                    occurred_at=monday + timedelta(days=1),
                    image_source_anchor=uuid4(),
                    sha256="a" * 64,
                )
                for _ in range(2)
            ]
        )
        focus = self.message(
            self.jordan, "I was home on Monday.", monday + timedelta(days=2)
        )
        ids, coverage = self.selected(focus)
        self.assertEqual(ids, {str(peer.pk)})
        self.assertFalse(coverage["limited"])

    def test_unplaced_accounts_can_share_an_explicit_date_within_the_bound(self):
        first = self.message(self.sam, "On 2026-05-14 I was home.", None)
        focus = self.message(self.jordan, "On 2026-05-14 I was away.", None)
        ids, coverage = self.selected(focus)
        self.assertEqual(ids, {str(first.pk)})
        self.assertEqual(coverage["period_comparisons"], 1)

    def test_named_day_matches_the_reported_local_date_on_a_date_only_import(self):
        peer = self.message(
            self.sam,
            "I spent Monday at the depot.",
            datetime(2026, 11, 5, 12, tzinfo=UTC),
        )
        # New Zealand's Monday midnight was still Sunday in UTC.
        focus = self.message(
            self.jordan, "I'm at home.", datetime(2026, 11, 1, 11, tzinfo=UTC)
        )
        export = self.create_evidence(DocumentEvidence)
        CommunicationContext.objects.create(
            case=self.case,
            message=focus,
            source_document=export,
            source_sha256=export.sha256,
            source_row=2,
            source_start=0,
            source_end=4,
            parser_version="imessage-csv-v1",
            timezone="Pacific/Auckland",
            raw_sender="Alex",
            raw_timestamp="2026-11-02",
        )
        ids, coverage = self.selected(focus)
        self.assertEqual(ids, {str(peer.pk)})
        self.assertEqual(coverage["period_comparisons"], 1)
        self.assertNotIn("nearby_comparisons", coverage)

    def test_limit_and_case_scope_apply_before_sending_text(self):
        moment = datetime(2026, 2, 5, tzinfo=UTC)
        self.message(self.sam, "Older", moment)
        focus = self.message(self.jordan, "Current", moment)
        with self.settings(PANDECT_ANALYSIS_MAX_SOURCES=1):
            ids, coverage = self.selected(focus)
        self.assertFalse(ids)
        self.assertTrue(coverage["limited"])
        with self.assertRaises(ValueError):
            select_message_lead_sources(self.other_case, focus)
