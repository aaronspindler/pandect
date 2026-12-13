from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest import TestCase as UnitTestCase
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.template.loader import render_to_string
from django.test import RequestFactory, TestCase

from core.analysis.errors import AnalysisError
from core.analysis.retries import retry_run
from core.analysis.services import start_run
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from people.models import Person
from phone.models import CommunicationContext, TextMessageEvidence
from text.analysis.contact_reader import contact_search_report
from text.analysis.contact_search import (
    OPERATION,
    analyze_contact_search,
    prepare_contact_search,
)
from text.analysis.contact_search_score import score_contact_search
from text.tests.test_writing_match import message
from text.writing_requests import start_full_writing_search


class ContactScoreTests(UnitTestCase):
    def scores(self, sample, references):
        records = []

        def append(writer, body):
            records.append(
                SimpleNamespace(
                    id=str(len(records)),
                    text=body,
                    item=SimpleNamespace(sender_id=writer, recipient_id="peer"),
                )
            )

        for body in sample:
            append("unknown", body)
        for writer, bodies in references.items():
            for body in bodies:
                append(writer, body)
        scope = {
            "sample_count": len(sample),
            "sample_skipped": 0,
            "contact_id": "unknown",
            "peer_id": "peer",
            "candidates": {
                writer: len(bodies) for writer, bodies in references.items()
            },
        }
        with patch(
            "text.analysis.contact_search_score.source_batches",
            side_effect=lambda case, scope, sources: [sources],
        ):
            return score_contact_search(None, scope, records, lambda n: None)[
                "contact_search"
            ]

    def test_contact_sample_excludes_copies_quotations_and_never_forces_a_result(self):
        query = message(80)
        first, copied = message(1), message(77)
        result = self.scores(
            [query, query, "> " + query],
            {
                "A": [first, first, message(2), copied, query],
                "B": [message(10, capitals=False), message(11, capitals=False), copied],
                "no outside writing": [],
            },
        )
        self.assertEqual((result["status"], result["sample_used"]), ("lead", 1))
        self.assertEqual(result["sample_source_ids"], ["0"])
        self.assertEqual(result["stability"]["trials"], 0)
        self.assertIsNone(result["ranked"][0]["closest_percent"])
        self.assertEqual([row["person_id"] for row in result["ranked"]], ["A", "B"])
        self.assertEqual([row["messages"] for row in result["ranked"]], [2, 2])
        self.assertEqual(result["reference_count"], 8)
        self.assertEqual(result["excluded"][0]["examined"], 0)
        self.assertEqual(
            self.scores(["all good"], {"A": [first]})["status"], "insufficient"
        )
        for sample, refs in [
            (query, {"A": [first]}),
            (query, {"A": [first, message(2)], "B": [message(3), message(4)]}),
        ]:
            with self.subTest(sample=sample, writers=list(refs)):
                self.assertEqual(self.scores([sample], refs)["status"], "inconclusive")

    def test_no_fit_checks_every_ranked_profile_and_keeps_the_nearest(self):
        query = message(80).replace(",", "!")
        references = {
            "A": [message(1), message(2)],
            "B": [message(10, capitals=False), message(11, capitals=False)],
        }
        result = self.scores([query], references)
        self.assertEqual(result["status"], "no_fit")
        self.assertEqual(result["ranked"][0]["person_id"], "A")
        self.assertTrue(all(not row["within_range"] for row in result["ranked"]))

        # One original can contribute a style score but cannot establish variation.
        references["B"].pop()
        self.assertEqual(self.scores([query], references)["status"], "inconclusive")

    def test_stability_is_repeatable_and_only_samples_contributing_originals(self):
        first = message(80)
        samples = [first, first, "> " + first, message(81)]
        references = {"A": [message(1)], "B": [message(2, capitals=False)]}
        result = self.scores(samples, references)
        self.assertEqual(result["sample_source_ids"], ["0", "3"])
        self.assertEqual(result["sample_used"], 2)
        self.assertEqual(result, self.scores(samples, references))
        self.assertEqual(result["stability"]["trials"], 200)
        self.assertEqual(result["stability"]["tied"], 0)
        self.assertEqual(result["stability"]["insufficient"], 0)
        self.assertEqual(
            [
                (row["closest_count"], row["closest_percent"])
                for row in result["ranked"]
            ],
            [(200, 100), (0, 0)],
        )
        # Stable rankings and the overall lead decision answer different questions.
        self.assertEqual(result["status"], "inconclusive")
        single = self.scores(samples, {"A": [message(1)]})
        self.assertEqual(single["stability"]["trials"], 0)
        self.assertIsNone(single["ranked"][0]["closest_percent"])

    def test_ties_and_inadequate_resamples_remain_in_the_denominator(self):
        refs = {"A": [message(1)], "B": [message(2, capitals=False)]}
        mixed = self.scores([message(80), message(81, capitals=False)], refs)
        stability = mixed["stability"]
        self.assertTrue(stability["full_sample_tied"])
        self.assertGreater(stability["tied"], 0)
        self.assertTrue(
            all(0 < row["closest_percent"] < 100 for row in mixed["ranked"])
        )
        self.assertEqual(
            sum(row["closest_count"] for row in mixed["ranked"]) + stability["tied"],
            stability["trials"],
        )
        for row in mixed["ranked"]:
            self.assertEqual(row["closest_percent"], 100 * row["closest_count"] / 200)
        sparse = self.scores([message(80), "One very brief line"], refs)
        stability = sparse["stability"]
        self.assertGreater(stability["insufficient"], 0)
        self.assertEqual(
            sparse["ranked"][0]["closest_count"] + stability["insufficient"],
            stability["trials"],
        )
        self.assertLess(sparse["ranked"][0]["closest_percent"], 100)
        inadequate = self.scores(["Too short", "Still too short"], refs)
        self.assertEqual(inadequate["stability"]["trials"], 0)
        self.assertTrue(inadequate["stability"]["reason"])

    def test_a_small_positive_gap_remains_distinct_from_exact_agreement(self):
        with patch("text.analysis.contact_search_score._distance", return_value=0.0001):
            result = self.scores([message(80)], {"A": [message(1)]})
        self.assertEqual(result["ranked"][0]["distance"], 0.001)
        self.assertIn("validation", result["authorship_estimate"]["reason"])

    def test_resegmented_short_messages_cannot_create_a_style_lead(self):
        words = message(60).split()[:30]
        lines = [" ".join(words[i : i + 5]) for i in range(0, len(words), 5)]
        joined = [" ".join(lines[:3]), " ".join(lines[3:])]
        independent = [message(9, capitals=False), message(10, capitals=False)]
        for sample, copies in [(lines, joined), (joined, lines)]:
            with self.subTest(sample_messages=len(sample)):
                result = self.scores(sample, {"A": copies, "B": independent})
                self.assertEqual(result["status"], "no_fit")
                self.assertEqual([row["person_id"] for row in result["ranked"]], ["B"])
                self.assertEqual(result["excluded"][0]["messages"], 0)

    def test_tiny_messages_must_cover_the_entire_reference(self):
        words = message(60).split()[:30]
        phrases = [" ".join(words[i : i + 3]) for i in range(0, len(words), 3)]
        pieces = [
            piece
            for i in range(0, len(words), 3)
            for piece in (words[i], " ".join(words[i + 1 : i + 3]))
        ]
        split = self.scores(pieces, {"A": phrases, "B": [message(9, capitals=False)]})
        self.assertEqual([row["person_id"] for row in split["ranked"]], ["B"])
        self.assertEqual(split["status"], "inconclusive")
        shared = " ".join(phrases[:3])
        independent = [f'ok "quoted text" the {message(9)}', f"the {message(10)}"]
        result = self.scores(
            ["ok", "the", *phrases],
            {"A": [shared, *independent], "B": ["the", "ok"]},
        )
        self.assertEqual(result["ranked"][0]["messages"], 2)
        self.assertEqual(result["excluded"][0]["messages"], 0)

        # Ten short references copied from the two longer contact messages
        # would otherwise be a distinct, adequate 30-word profile.
        sample = [" ".join(phrases[:5]), " ".join(phrases[5:])]
        result = self.scores(sample, {"A": phrases, "B": independent})
        self.assertEqual(result["status"], "no_fit")
        self.assertEqual([row["person_id"] for row in result["ranked"]], ["B"])
        self.assertEqual(result["excluded"][0]["messages"], 0)


class ContactSelectionTests(EvidenceViewTestMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.peer = Person.objects.create(case=cls.case, first_name="Correspondent")
        cls.writer = Person.objects.create(case=cls.case, first_name="Reference")
        cls.day = datetime(2026, 1, 1, tzinfo=UTC)

    def message(self, sender, recipient, body, day=0):
        return TextMessageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Original message",
            body=body,
            sender=sender,
            recipient=recipient,
            occurred_at=self.day + timedelta(days=day),
        )

    def test_capped_writer_sample_spans_history_and_only_selected_pairs_are_excluded(
        self,
    ):
        study = self.message(self.person, self.peer, message(999))
        self.message(
            self.peer, self.person, message(998)
        )  # Reply in the studied conversation.
        self.message(self.person, self.writer, message(997))
        unstudied = self.message(self.writer, self.person, message(123), day=-4)
        originals = [
            self.message(self.writer, self.peer, message(100 + i), day=i)
            for i in range(12)
        ]
        self.message(self.peer, self.writer, "z" * 2049)
        with patch("text.analysis.contact_search.REFERENCE_MESSAGES", 3):
            scope, snapshots = prepare_contact_search(
                self.case, contact_id=self.person.pk, message_ids=[study.pk]
            )
            ids = [x["evidence_id"] for x in snapshots]
            self.assertEqual(
                ids, [str(m.pk) for m in [study, unstudied, originals[4], originals[8]]]
            )
            self.assertEqual(scope["candidates"][str(self.writer.pk)], 13)
            self.assertEqual(scope["candidates"][str(self.peer.pk)], 1)
            self.assertEqual(scope["sample_count"], 1)

    def test_selection_must_belong_to_contact_and_pair(self):
        right = self.message(self.person, self.peer, message(1))
        reply = self.message(self.peer, self.person, message(2))
        other_pair = self.message(self.person, self.writer, message(3))
        for ids in (
            [right.pk, reply.pk],
            [other_pair.pk],
            [right.pk, right.pk],
            [uuid4()],
        ):
            with (
                self.subTest(ids=ids),
                self.assertRaises((AnalysisError, ValidationError)),
            ):
                prepare_contact_search(
                    self.case,
                    contact_id=self.person.pk,
                    peer_id=self.peer.pk,
                    message_ids=ids,
                )

    def test_saved_style_matches_render_separately_from_authorship_estimates(self):
        self.message(self.person, self.peer, message(80))
        self.message(self.writer, self.peer, message(1))
        other = Person.objects.create(case=self.case, first_name="Other writer")
        self.message(other, self.peer, message(2, capitals=False))
        scope, snapshots = prepare_contact_search(
            self.case, contact_id=self.person.pk, peer_id=self.peer.pk
        )
        result = analyze_contact_search(self.case, scope, snapshots)["contact_search"]
        current = contact_search_report(self.case, snapshots, result, {}, scope=scope)
        self.assertEqual(current["ranked"][0]["style_match"], 100)
        self.assertLess(current["ranked"][1]["style_match"], 100)
        self.assertFalse(current["ranked"][0]["style_match_approximate"])
        self.assertEqual([row["person"] for row in current["excluded"]], [self.peer])

        legacy_result = {
            key: value
            for key, value in result.items()
            if key not in {"style_match_method", "authorship_estimate", "stability"}
        }
        legacy = contact_search_report(
            self.case, snapshots, legacy_result, {}, scope=scope
        )
        self.assertTrue(legacy["ranked"][0]["style_match_approximate"])
        request = RequestFactory().get("/")
        request.user = self.users["viewer"]
        for report, score in [(current, "100/100"), (legacy, "About 100/100")]:
            with self.subTest(score=score):
                rendered = render_to_string(
                    "text/contact_search_result.html",
                    {"case": self.case, "report": report},
                    request=request,
                )
                self.assertIn(f"<strong>{score}</strong>", rendered)
                self.assertEqual(rendered.count("<dt>Style match</dt>"), 3)
                self.assertEqual(rendered.count("<dt>Authorship estimate</dt>"), 3)
                self.assertEqual(rendered.count("<dd>Unavailable</dd>"), 4)
                self.assertIn("requires independent validation", rendered)
                self.assertNotIn(
                    "A recommended minimum sample size still needs validation.",
                    rendered,
                )

    def test_group_references_require_an_independent_thread_when_studying_groups(self):
        def group(sender, thread, index):
            raw = f"Group export {index}".encode()
            document = DocumentEvidence.objects.create(
                case=self.case,
                uploaded_by=self.case.owner,
                title="Test export",
                file=SimpleUploadedFile("group.csv", raw),
            )
            record = TextMessageEvidence.objects.create(
                case=self.case,
                uploaded_by=self.case.owner,
                sender=sender,
                group_source=document,
                title="Test group original",
                body=message(index),
            )
            CommunicationContext.objects.create(
                case=self.case,
                message=record,
                source_document=document,
                source_sha256=document.sha256,
                source_row=1,
                source_start=0,
                source_end=len(raw),
                parser_version="imessage-csv-v1",
                timezone="UTC",
                raw_sender="Test sender",
                native_thread_id=thread,
            )
            return record

        known = group(self.person, "studied", 1)
        unidentified = group(self.person, "", 2)
        group(self.writer, "studied", 3)
        other_group = group(self.writer, "independent", 4)
        group(self.writer, "", 5)
        direct = self.message(self.writer, self.peer, message(6))
        for studied, expected in [
            (known, [direct, other_group]),
            (unidentified, [direct]),
        ]:
            with self.subTest(studied=studied.pk):
                scope, snapshots = prepare_contact_search(
                    self.case, contact_id=self.person.pk, message_ids=[studied.pk]
                )
                self.assertCountEqual(
                    [row["evidence_id"] for row in snapshots[1:]],
                    [str(m.pk) for m in expected],
                )
                run, _ = start_full_writing_search(
                    self.users["owner"],
                    self.case.pk,
                    contact_id=self.person.pk,
                    message_ids=[studied.pk],
                )
                self.assertCountEqual(
                    [
                        row["evidence_id"]
                        for row in run.inputs
                        if row["writing_role"] == "reference"
                    ],
                    [str(m.pk) for m in expected],
                )
                result = analyze_contact_search(self.case, scope, snapshots)[
                    "contact_search"
                ]
                self.assertEqual(result["ranked"][0]["conversations"], len(expected))

    def test_retry_preserves_references_when_new_originals_arrive(self):
        self.message(self.person, self.person, message(1))
        self.message(self.writer, self.peer, message(2))
        run_id = uuid4()

        def submit():
            return start_run(
                self.users["editor"],
                self.case.pk,
                OPERATION,
                [],
                parameters={
                    "contact_id": str(self.person.pk),
                    "peer_id": str(self.person.pk),
                    "whole": True,
                    "ruled_out_ids": [],
                },
                submission_id=run_id,
            )

        first, created = submit()
        self.assertTrue(created)
        duplicate, created = submit()
        self.assertFalse(created)
        self.assertEqual(first.pk, duplicate.pk)
        self.message(self.writer, self.peer, message(3))
        duplicate, created = submit()
        self.assertFalse(created)
        self.assertEqual(first.pk, duplicate.pk)
        retry, created = retry_run(
            self.users["editor"], self.case, first, submission_id=uuid4()
        )
        self.assertTrue(created)
        self.assertEqual(retry.inputs, first.inputs)
        self.assertEqual(retry.parameters, first.parameters)
