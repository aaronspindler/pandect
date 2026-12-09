import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.test import SimpleTestCase, TestCase, override_settings

from core.analysis.errors import AnalysisError
from core.analysis.execution import (
    case_grant_revision,
    snapshot_execution,
    transfer_scope,
)
from core.analysis.navigation import finding_url
from core.analysis.projection import is_ai_suggestion
from core.analysis.result_validation import validate_output
from core.analysis.services import start_run
from core.analysis.sources import Source
from core.analysis.tests.test_gateway import CONFIG
from core.analysis.tests.testing import approve_scopes
from core.analysis.worker import process_run
from core.evidence.retention import set_evidence_archive
from core.models import AnalysisFinding
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from people.models import Person
from phone.analysis.message_leads import MAX_CHARACTERS, detect_message_leads
from phone.models import CommunicationContext, TextMessageEvidence


class MessageLeadTests(SimpleTestCase):
    def setUp(self):
        self.case = uuid4()
        self.sender, self.jordan, self.sam = uuid4(), uuid4(), uuid4()

    def message(self, body, *, sender=None, recipient=None, group=None, days=0):
        return Source(
            str(uuid4()),
            "text-message",
            SimpleNamespace(
                pk=uuid4(),
                case_id=self.case,
                is_archived=False,
                body=body,
                sender_id=sender or self.sender,
                recipient_id=recipient if group else (recipient or self.jordan),
                group_source_id=group,
                occurred_at=datetime(2026, 1, 20, 9, tzinfo=UTC) + timedelta(days=days),
            ),
        )

    def analyze(self, focus, peers, rows):
        client = Mock(return_value={"items": rows})
        sources = [*peers, focus]  # Selection identity remains stable when reordered.
        result = detect_message_leads(
            sources, {"focus_message": str(focus.item.pk)}, infer=client
        )
        validate_output(result, sources)
        prompt, schema = client.call_args.args
        self.assertEqual(schema["properties"]["items"]["type"], "array")
        return result, json.loads(prompt.split("\n", 1)[1])

    def citation(self, source, quote=None, **kwargs):
        return {"source_id": source.id, "quote": quote or source.text, **kwargs}

    def test_same_sender_direct_accounts_have_two_verifiable_sources(self):
        focus = self.message("On Monday at six I was home.")
        other = self.message(
            "At six on Monday I was still on the ferry.", recipient=self.sam, days=2
        )
        row = {
            "category": "conflict",
            "citations": [self.citation(focus), self.citation(other)],
        }
        result, records = self.analyze(focus, [other], [row, row])
        (finding,) = result["items"]
        self.assertEqual(finding["source_ids"], [focus.id, other.id])
        self.assertEqual(
            finding["anchors"],
            [s.anchor(start=0, end=len(s.text)) for s in (focus, other)],
        )
        self.assertEqual(
            finding["values"], {"category": "conflict", "status": "AI suggestion"}
        )
        self.assertEqual([r["role"] for r in records], ["comparison", "focus"])
        self.assertEqual(records[0]["sender"], records[1]["sender"])
        self.assertNotEqual(records[0]["recipient"], records[1]["recipient"])
        self.assertNotEqual(records[0]["sent_at"], records[1]["sent_at"])
        self.assertNotIn(str(self.sender), str(records))

    def test_group_cue_and_context_use_the_same_retained_group(self):
        group = uuid4()
        context = self.message(
            "Rory can read the tally here.", group=group, sender=self.sam
        )
        focus = self.message("Then put our real totals in the other chat.", group=group)
        row = {
            "category": "coordination",
            "citations": [self.citation(focus), self.citation(context)],
        }
        result, records = self.analyze(focus, [context], [row])
        self.assertEqual(result["items"][0]["values"]["category"], "coordination")
        self.assertTrue(all(r["recipient"] == "group" for r in records))
        self.assertNotEqual(records[0]["sender"], records[1]["sender"])

    def test_strongest_category_for_each_focus_span_wins_in_either_order(self):
        focus = self.message("Use our other chat. Later, ring my mobile.")
        context = self.message(
            "Rory reads these messages.", sender=self.jordan, recipient=self.sender
        )
        first = self.citation(focus, "Use our other chat.")
        second = self.citation(focus, "ring my mobile")
        hint = {"category": "hint", "citations": [first]}
        separate_hint = {"category": "hint", "citations": [second]}
        for category in ("coordination", "secrecy"):
            concrete = {
                "category": category,
                "citations": [first, self.citation(context)],
            }
            for rows in (
                [hint, concrete, separate_hint],
                [separate_hint, concrete, hint],
            ):
                with self.subTest(category=category, first=rows[0]["category"]):
                    result, _ = self.analyze(focus, [context], rows)
                    self.assertCountEqual(
                        [
                            (
                                item["values"]["category"],
                                item["text"],
                                item["source_ids"],
                            )
                            for item in result["items"]
                        ],
                        [
                            (category, first["quote"], [focus.id, context.id]),
                            ("hint", second["quote"], [focus.id]),
                        ],
                    )

    def test_same_cue_keeps_richest_validated_context_regardless_of_order(self):
        focus = self.message("Then send it in the other chat.")
        first = self.message(
            "Rory sees this.", sender=self.jordan, recipient=self.sender
        )
        second = self.message(
            "Jo reads these.", sender=self.jordan, recipient=self.sender
        )
        contexts = [first, second]

        def coordination(*sources):
            return {
                "category": "coordination",
                "citations": [self.citation(message) for message in (focus, *sources)],
            }

        for candidates, expected in (
            (
                [coordination(first), coordination(first, second)],
                [focus.id, first.id, second.id],
            ),
            # Equal-length quotes from different originals need a stable tie-break.
            ([coordination(first), coordination(second)], None),
        ):
            with self.subTest(expected=expected):
                forward, _ = self.analyze(focus, contexts, candidates)
                reverse, _ = self.analyze(focus, contexts, list(reversed(candidates)))
                self.assertEqual(forward["items"], reverse["items"])
                (winner,) = forward["items"]
                if expected:
                    self.assertEqual(winner["source_ids"], expected)

    def test_shared_focus_account_retains_each_independent_comparison(self):
        focus = self.message("I was at home at six.")
        ferry = self.message("I was on the ferry at six.", recipient=self.sam)
        office = self.message("I was in the office at six.", recipient=uuid4())
        rows = [
            {
                "category": "conflict",
                "citations": [self.citation(focus), self.citation(peer)],
            }
            for peer in (ferry, office)
        ]
        result, _ = self.analyze(focus, [ferry, office], rows)
        self.assertCountEqual(
            [item["source_ids"] for item in result["items"]],
            [[focus.id, ferry.id], [focus.id, office.id]],
        )

    def test_individual_cues_survive_without_context(self):
        for category, body, group in [
            ("secrecy", "Please leave Rory out of the pickup details.", uuid4()),
            ("hint", "Ring me on my mobile instead.", None),
        ]:
            with self.subTest(category=category):
                focus = self.message(body, group=group)
                result, _ = self.analyze(
                    focus,
                    [],
                    [{"category": category, "citations": [self.citation(focus)]}],
                )
                self.assertEqual(result["items"][0]["text"], body)
                self.assertEqual(result["items"][0]["values"]["category"], category)

    def test_focus_and_destination_topology_checked_independently_of_model(self):
        focus = self.message("I was at the wharf.")
        peer = self.message("I was in the hills.", recipient=self.sam)
        context = self.message(
            "I met you at the wharf.", sender=self.jordan, recipient=self.sender
        )
        group = self.message("I met you at the wharf.", group=uuid4())
        for description, other, category, citations, error in [
            (
                "different conversation cue",
                peer,
                "secrecy",
                [focus, peer],
                AnalysisError,
            ),
            (
                "incoming reply as competing account",
                context,
                "conflict",
                [focus, context],
                AnalysisError,
            ),
            ("single statement", peer, "conflict", [focus], AnalysisError),
            ("wrong focus", peer, "secrecy", [peer], AnalysisError),
            ("same original twice", peer, "conflict", [focus, focus], AnalysisError),
            (
                "group as direct recipient",
                group,
                "conflict",
                [focus, group],
                ValidationError,
            ),
        ]:
            with self.subTest(description=description), self.assertRaises(error):
                self.analyze(
                    focus,
                    [other],
                    [
                        {
                            "category": category,
                            "citations": [self.citation(s) for s in citations],
                        }
                    ],
                )
        foreign = self.message("Foreign", recipient=self.sam)
        foreign.item.case_id = uuid4()
        client = Mock()
        with self.assertRaises(ValidationError):
            detect_message_leads(
                [focus, foreign], {"focus_message": str(focus.item.pk)}, infer=client
            )
        client.assert_not_called()

    def test_invalid_provider_output_is_not_published(self):
        focus = self.message("Call me. Call me.")
        for citation in (
            self.citation(focus, "Invented"),
            self.citation(focus, "Call me."),
            self.citation(focus, "Call me.", start=1),
            self.citation(focus, start=True),
            {"source_id": str(uuid4()), "quote": "Call me."},
        ):
            with self.subTest(citation=citation), self.assertRaises(AnalysisError):
                self.analyze(focus, [], [{"category": "hint", "citations": [citation]}])
        row = {
            "category": "hint",
            "citations": [self.citation(focus, "Call me.", start=9)],
        }
        result, _ = self.analyze(focus, [], [row])
        self.assertEqual(result["items"][0]["anchors"], [focus.anchor(start=9, end=17)])

    def test_no_lead_and_no_usable_text_remain_distinct(self):
        focus = self.message("I never asked you to keep the deposit from Rory.")
        result, _ = self.analyze(focus, [], [])
        self.assertEqual((result["outcome"], result["items"]), ("empty", []))
        for body, expected in [
            (" ", "insufficient"),
            ("x" * (MAX_CHARACTERS + 1), None),
        ]:
            source = self.message(body)
            client = Mock()
            params = {"focus_message": str(source.item.pk)}
            if expected:
                result = detect_message_leads([source], params, infer=client)
                self.assertEqual(result["outcome"], expected)
            else:
                with self.assertRaises(AnalysisError):
                    detect_message_leads([source], params, infer=client)
            client.assert_not_called()

    def test_truncated_candidate_selection_discloses_partial_coverage(self):
        focus = self.message("Statements outside the bounded comparison are unknown.")
        result = detect_message_leads(
            [focus],
            {"focus_message": str(focus.item.pk), "lead_coverage": {"limited": True}},
            infer=Mock(return_value={"items": []}),
        )
        self.assertEqual(result["outcome"], "partial")
        self.assertTrue(result["warnings"])


@override_settings(PANDECT_AI_GATEWAY=CONFIG)
class MessageLeadPublicationTests(EvidenceViewTestMixin, TestCase):
    def external_grant_kwargs(self):
        self.case.external_ai_enabled = True
        self.case.save(update_fields=["external_ai_enabled"])
        route = snapshot_execution("message_leads", {}, case=self.case)
        approve_scopes(
            self.case, self.case.owner, [transfer_scope("message_leads", route)]
        )
        return {
            "approved_execution": route,
            "external_grant_revision": case_grant_revision(
                self.case, "message_leads", route
            ),
        }

    def setUp(self):
        super().setUp()
        self.messages = []
        for name, body in (
            ("Jordan", "I was home at six."),
            ("Sam", "I was in Paris at six."),
        ):
            self.messages.append(
                TextMessageEvidence.objects.create(
                    case=self.case,
                    sender=self.person,
                    uploaded_by=self.users["owner"],
                    recipient=Person.objects.create(case=self.case, first_name=name),
                    title="Synthetic account",
                    body=body,
                    occurred_at=datetime(2026, 1, 21, 10, tzinfo=UTC)
                    if name == "Jordan"
                    else None,
                )
            )
        self.run, _ = start_run(
            self.users["owner"],
            self.case.pk,
            "message_leads",
            [{"kind": "text-message", "id": str(m.pk)} for m in self.messages],
            parameters={"focus_message": str(self.messages[0].pk)},
            **self.external_grant_kwargs(),
        )
        self.response = {
            "items": [
                {
                    "category": "conflict",
                    "citations": [
                        {"source_id": s["id"], "quote": m.body}
                        for s, m in zip(self.run.inputs, self.messages, strict=True)
                    ],
                }
            ]
        }

    def test_approved_worker_publishes_both_citations_as_one_ai_suggestion(self):
        with patch(
            "core.analysis.gateway.GatewayClient.infer", return_value=self.response
        ):
            process_run(self.run.pk)
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, "complete")
        finding = AnalysisFinding.objects.get(result__run=self.run)
        self.assertTrue(
            is_ai_suggestion(self.run.operation, finding.result.data["items"][0])
        )
        self.assertEqual(
            set(finding.sources.values_list("evidence_id", flat=True)),
            {m.pk for m in self.messages},
        )

    def test_payload_preserves_literal_date_without_inventing_a_send_time(self):
        raw = "2026-01-22"
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Synthetic export",
            file=ContentFile(raw.encode(), name="export.csv"),
        )
        CommunicationContext.objects.create(
            case=self.case,
            message=self.messages[0],
            source_document=document,
            source_sha256=document.sha256,
            source_row=2,
            source_start=0,
            source_end=len(raw),
            parser_version="imessage-csv-v1",
            timezone="Pacific/Kiritimati",
            raw_sender="Sender",
            raw_timestamp=raw,
        )
        with patch(
            "core.analysis.gateway.GatewayClient.infer", return_value=self.response
        ) as infer:
            process_run(self.run.pk)
        records = json.loads(infer.call_args.args[0].split("\n", 1)[1])
        self.assertEqual(
            [(r["reported_day"], r["sent_at"]) for r in records],
            [(raw, None), (None, None)],
        )
        self.client.force_login(self.users["viewer"])
        detail = self.client.get(finding_url(self.case.pk, self.run.pk, 0))
        self.assertContains(detail, 'datetime="2026-01-22"')
        self.assertContains(detail, "Date only")
        self.assertIsNone(detail.context["items"][0]["display_sources"][0]["sent_at"])

    def test_archiving_a_source_during_analysis_stops_publication(self):
        def archive_peer(*args):
            set_evidence_archive(
                self.users["owner"],
                self.case.pk,
                "text-message",
                self.messages[1].pk,
                archived=True,
            )
            return self.response

        with patch(
            "core.analysis.gateway.GatewayClient.infer", side_effect=archive_peer
        ):
            self.assertEqual(process_run(self.run.pk), "source_archived")
        self.assertFalse(AnalysisFinding.objects.filter(result__run=self.run).exists())

    def test_reader_shows_only_two_quoted_messages_from_three_selected_inputs(self):
        jordan = self.messages[0].recipient
        context = TextMessageEvidence.objects.create(
            case=self.case,
            sender=jordan,
            recipient=self.person,
            uploaded_by=self.users["owner"],
            title="Synthetic reply",
            body="Ren reads this chat. The totals are still estimates.",
        )
        focus = TextMessageEvidence.objects.create(
            case=self.case,
            sender=self.person,
            recipient=jordan,
            uploaded_by=self.users["owner"],
            title="Synthetic response",
            body="Then send the totals in our other chat.",
        )
        inputs = [focus, context, self.messages[1]]
        run, _ = start_run(
            self.users["owner"],
            self.case.pk,
            "message_leads",
            [{"kind": "text-message", "id": str(m.pk)} for m in inputs],
            parameters={"focus_message": str(focus.pk)},
            **self.external_grant_kwargs(),
        )
        quotes = [focus.body, "Ren reads this chat."]
        row = {
            "category": "coordination",
            "citations": [
                {"source_id": run.inputs[index]["id"], "quote": quote}
                for index, quote in enumerate(quotes)
            ],
        }
        with patch(
            "core.analysis.gateway.GatewayClient.infer", return_value={"items": [row]}
        ):
            process_run(run.pk)
        self.client.force_login(self.users["viewer"])
        response = self.client.get(finding_url(self.case.pk, run.pk, 0))
        self.assertEqual(response.status_code, 200)
        cited = response.context["items"][0]["display_sources"]
        self.assertEqual([s["excerpt"] for s in cited], quotes)
        self.assertEqual(
            [s["reported_sender"] for s in cited], [str(self.person), str(jordan)]
        )
        for source, message in zip(cited, inputs[:2], strict=True):
            self.assertIn(str(message.pk), source["context_link"][0])
        self.assertNotContains(response, "The totals are still estimates.")
        self.assertNotContains(response, self.messages[1].body)
