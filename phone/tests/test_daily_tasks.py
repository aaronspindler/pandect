"""Exercise the daily report queue, source changes, and authorized gateway use."""

import json
from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch
from urllib.error import URLError

from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from core.analysis.automatic import start_added_evidence_analysis
from core.analysis.execution import snapshot_execution, transfer_scope
from core.analysis.tests.test_gateway import CONFIG, response
from core.analysis.tests.testing import approve_scopes, revoke_case_execution
from core.evidence.deletion import execute_deletion, plan_deletion
from core.evidence.deletion_plan import CASE_CONFLICT
from core.evidence.retention import set_evidence_archive
from core.evidence.source_clocks import message_recorded_days
from core.models import GatewayRequest
from core.task_delivery import TaskDelivery, TaskStatus, execute_delivery
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from people.models import Person
from phone.analysis.daily import analyze_day
from phone.daily_conversations import (
    DAILY_OPERATION,
    DELIVERY_LEASE,
    daily_overview,
    daily_pair,
    daily_reports_for_deletion,
    daily_timeline,
    daily_zone,
)
from phone.daily_tasks import (
    generate_daily_report,
    prepare_daily_reports,
    retry_daily_analysis,
    wake_case_daily_analysis,
)
from phone.models import (
    CommunicationContext,
    ConversationPairRevision,
    DailyConversationReport,
    TextMessageEvidence,
)

FIRST_DAY = date(2026, 5, 3)
LATER_DAY = date(2026, 5, 5)
TASKS = (prepare_daily_reports.module_path, generate_daily_report.module_path)


@override_settings(PANDECT_AI_GATEWAY=CONFIG)
class DailyReportTaskTests(EvidenceViewTestMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.correspondent = Person.objects.create(case=cls.case, first_name="Blair")

    def message(self, day=FIRST_DAY, **kwargs):
        return TextMessageEvidence.objects.create(
            **(
                {
                    "case": self.case,
                    "uploaded_by": self.users["owner"],
                    "sender": self.person,
                    "recipient": self.correspondent,
                    "title": "Synthetic message",
                    "body": "The pickup is at six.",
                    "occurred_at": datetime(
                        day.year, day.month, day.day, 15, tzinfo=UTC
                    ),
                }
                | kwargs
            )
        )

    def approve(self):
        self.case.reporting_timezone = "America/Toronto"
        self.case.daily_reports_enabled = True
        self.case.external_ai_enabled = True
        self.case.save(
            update_fields=(
                "reporting_timezone",
                "daily_reports_enabled",
                "external_ai_enabled",
            )
        )
        execution = snapshot_execution(DAILY_OPERATION, {}, case=self.case)
        approve_scopes(
            self.case,
            self.users["owner"],
            [transfer_scope(DAILY_OPERATION, execution)],
        )
        wake_case_daily_analysis(self.case.pk)

    def export_source(self, message, *, raw_timestamp=""):
        original = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Synthetic message export",
            file=ContentFile(b"Synthetic message row", name="messages.csv"),
        )
        CommunicationContext.objects.create(
            case=self.case,
            message=message,
            source_document=original,
            source_sha256=original.sha256,
            source_row=1,
            source_start=0,
            source_end=21,
            parser_version="synthetic-v1",
            timezone="America/Toronto",
            raw_sender="Synthetic export participant",
            raw_timestamp=raw_timestamp,
        )
        return original

    def ready(self):
        return TaskDelivery.objects.ready().filter(task_path__in=TASKS)

    def drain(self):
        for _ in range(40):
            if not (job := self.ready().first()):
                return
            execute_delivery(job.pk)
        self.fail("Daily report tasks did not settle.")

    def provider(self, request, **kwargs):
        prompt = json.loads(json.loads(request.data)["messages"][1]["content"])["task"]
        messages = json.loads(prompt.split("\nMessages:\n", 1)[1])
        senders = {message["sender_id"]: message for message in messages}

        def cite(message):
            return {"source_id": message["source_id"], "quote": message["text"][:20]}

        return response(
            {
                "success": True,
                "result": {
                    "response": json.dumps(
                        {
                            "summary": (
                                f"reported sender {messages[0]['sender_id']} "
                                "discussed a pickup."
                            ),
                            "citations": [cite(messages[0])],
                            "sentiments": [
                                {
                                    "sender_id": sender,
                                    "label": "neutral",
                                    "citations": [cite(message)],
                                }
                                for sender, message in senders.items()
                            ],
                        }
                    ),
                    "usage": {"prompt_tokens": 18, "completion_tokens": 7},
                },
            }
        )

    @patch("phone.daily_tasks.DAYS_PER_STEP", 1)
    def test_approval_processes_retained_pairs_and_counts_one_usage_per_request(self):
        first = self.message()
        reply = self.message(
            sender=self.correspondent, recipient=self.person, body="I will be there."
        )
        late = self.message(LATER_DAY)
        date_only = self.message(date(2026, 5, 1), body="Date only, no time recorded.")
        self.export_source(date_only, raw_timestamp="2026-05-07")
        third = Person.objects.create(case=self.case, first_name="Jordan")
        other_pair = self.message(recipient=third)
        self.message(recipient=self.person, body="Self message must stay out.")
        self.message(occurred_at=None, body="Undated message must stay out.")
        foreign_sender = Person.objects.create(
            case=self.other_case, first_name="Foreign sender"
        )
        foreign_recipient = Person.objects.create(
            case=self.other_case, first_name="Foreign recipient"
        )
        self.message(
            case=self.other_case,
            uploaded_by=self.users["outsider"],
            sender=foreign_sender,
            recipient=foreign_recipient,
            body="Other case message must stay out.",
        )
        wake_case_daily_analysis(self.case.pk)
        self.assertEqual(self.ready().count(), 0)

        self.approve()
        wake_case_daily_analysis(self.case.pk)
        self.assertEqual(self.ready().count(), 1)
        with patch("core.analysis.gateway.build_opener") as build:
            build.return_value.open.side_effect = self.provider
            self.drain()
            self.assertEqual(build.return_value.open.call_count, 4)
            for call in build.return_value.open.call_args_list:
                self.assertNotIn(b"must stay out", call.args[0].data)

        reports = list(DailyConversationReport.objects.filter(current=True))
        self.assertEqual(len(reports), 4)
        self.assertEqual({report.case_id for report in reports}, {self.case.pk})
        self.assertEqual({report.status for report in reports}, {"complete"})
        self.assertCountEqual(
            [set(report.source_ids) for report in reports],
            [
                {str(first.pk), str(reply.pk)},
                {str(late.pk)},
                {str(date_only.pk)},
                {str(other_pair.pk)},
            ],
        )
        usage = GatewayRequest.objects.filter(
            operation=GatewayRequest.Operation.DAILY_REPORT
        )
        self.assertCountEqual(
            usage.values_list("daily_report_id", flat=True), [r.pk for r in reports]
        )
        self.assertEqual(
            set(usage.values_list("input_tokens", "output_tokens")), {(18, 7)}
        )
        breakdown = daily_overview(self.case, self.person, self.correspondent, 1)
        self.assertEqual(breakdown["undated_count"], 1)
        by_day = {row["day"]: row for row in breakdown["page_obj"]}
        self.assertEqual(by_day[date(2026, 5, 4)]["status"], "empty")
        self.assertEqual(by_day[date(2026, 5, 7)]["status"], "complete")
        self.assertEqual(
            (by_day[FIRST_DAY]["first_count"], by_day[FIRST_DAY]["second_count"]),
            (1, 1),
        )
        self.assertNotIn("reported sender", by_day[FIRST_DAY]["summary"])

    def test_recorded_date_cursor_selects_distinct_source_days_in_one_query(self):
        for raw in ("20260501", "2026-05-01", "2026-W21-3", "2026-02-30"):
            self.export_source(self.message(), raw_timestamp=raw)
        self.message(LATER_DAY)
        timeline = daily_timeline(self.case, self.person, self.correspondent)
        with self.assertNumQueries(1):
            days = message_recorded_days(
                timeline,
                self.case,
                tzinfo=daily_zone(self.case),
                after=date(2026, 5, 1),
                limit=1,
            )
        self.assertEqual(days, [LATER_DAY])
        overview = daily_overview(self.case, self.person, self.correspondent, 1)
        self.assertEqual(overview["undated_count"], 1)
        by_day = {row["day"]: row["first_count"] for row in overview["page_obj"]}
        self.assertEqual(by_day[date(2026, 5, 1)], 2)
        self.assertEqual(by_day[date.fromisoformat("2026-W21-3")], 1)

    def test_configured_limit_and_oversize_text_leave_counts_without_transfers(self):
        originals = [self.message() for _ in range(3)]
        self.message(LATER_DAY, body="x" * 64_001)
        self.approve()
        with patch("core.analysis.gateway.build_opener") as build:
            build.return_value.open.side_effect = self.provider
            with override_settings(PANDECT_ANALYSIS_MAX_SOURCES=2):
                self.drain()
                build.assert_not_called()
                self.assertFalse(DailyConversationReport.objects.exists())
                overview = daily_overview(self.case, self.person, self.correspondent, 1)
                rows = {row["day"]: row for row in overview["page_obj"]}
                self.assertEqual(
                    (rows[FIRST_DAY]["status"], rows[FIRST_DAY]["first_count"]),
                    ("insufficient", 3),
                )
                self.assertEqual(rows[LATER_DAY]["status"], "insufficient")
            with override_settings(PANDECT_ANALYSIS_MAX_SOURCES=3):
                wake_case_daily_analysis(self.case.pk)
                self.drain()
            self.assertEqual(build.return_value.open.call_count, 1)
            report = DailyConversationReport.objects.get()
            self.assertEqual(report.status, "complete")
            self.assertCountEqual(
                report.source_ids, [str(item.pk) for item in originals]
            )

    def test_deletion_of_legacy_over_limit_days_uses_original_calendar_and_time(self):
        timed = self.message(occurred_at=datetime(2026, 5, 4, 2, tzinfo=UTC))
        date_only = self.message(LATER_DAY)
        self.export_source(date_only, raw_timestamp="2026-05-03")
        unrelated = self.message(LATER_DAY)
        third = Person.objects.create(case=self.case, first_name="Jordan")
        different_pair = self.message(recipient=third)
        pair = daily_pair(self.case, self.person, self.correspondent).get()
        legacy = DailyConversationReport.objects.create(
            case=self.case,
            pair=pair,
            day=FIRST_DAY,
            configuration="America/Toronto:daily-conversation-1",
            digest="a" * 64,
            status="insufficient",
            source_ids=[],
            source_count=501,
            current=False,
        )
        utc = DailyConversationReport.objects.create(
            case=self.case,
            pair=pair,
            day=timed.occurred_at.date(),
            configuration="UTC:daily-conversation-1",
            digest="b" * 64,
            status="insufficient",
            source_ids=[],
            source_count=501,
            current=False,
        )
        later_addition = self.message()
        self.assertCountEqual(
            daily_reports_for_deletion(self.case, [timed.pk]), [legacy, utc]
        )
        self.assertEqual(
            list(daily_reports_for_deletion(self.case, [date_only.pk])), [legacy]
        )
        review = plan_deletion(date_only, "text-message")
        self.assertFalse(review.blocker)
        entry = next(row for row in review.entries if row["id"] == str(legacy.pk))
        self.assertIn("possible source match", entry["name"])
        self.assertFalse(
            daily_reports_for_deletion(
                self.case, [unrelated.pk, different_pair.pk, later_addition.pk]
            ).exists()
        )

    def test_processing_shows_active_failed_and_finished_reports_and_opens_the_day(
        self,
    ):
        self.message()
        late = self.message(FIRST_DAY + timedelta(days=45))
        self.approve()
        prepare_daily_reports.call(str(self.case.pk))
        self.login("editor")
        url = reverse("core:analysis:processing", args=(self.case.pk,))
        activity = reverse("cases:activity", args=(self.case.pk,))
        queued_snapshot = self.client.get(activity).json()
        self.assertTrue(queued_snapshot["active"])
        page = self.client.get(url)
        self.assertEqual(len(page.context["pending_work"]["daily"]["page"]), 2)
        self.assertFalse(page.context["running_work"]["daily"]["page"])
        self.assertTrue(page.context["live_pending"])
        self.assertEqual(
            next(
                row["count"]
                for row in page.context["processing_summary"]
                if row["label"] == "Waiting"
            ),
            2,
        )
        with patch("core.analysis.gateway.build_opener") as build:

            def respond(request, **kwargs):
                if build.return_value.open.call_count == 1:
                    raise URLError("Synthetic failure")
                return self.provider(request, **kwargs)

            build.return_value.open.side_effect = respond
            self.drain()
        page = self.client.get(url)
        self.assertContains(page, "Failed daily conversation reports")
        self.assertNotContains(page, "Daily conversation report history")
        history = self.client.get(url, {"history": "1"})
        self.assertContains(history, "Daily conversation report history · 2")
        self.assertContains(page, str(self.correspondent))
        self.assertFalse(page.context["pending_work"]["daily"]["page"])
        self.assertFalse(page.context["running_work"]["daily"]["page"])
        totals = {
            row["label"]: row["count"] for row in page.context["processing_summary"]
        }
        self.assertEqual((totals["Failed"], totals["Finished"]), (1, 1))
        finished = self.client.get(activity).json()
        self.assertFalse(finished["active"])
        self.assertGreater(
            finished["versions"]["work"], queued_snapshot["versions"]["work"]
        )
        pair = ConversationPairRevision.objects.get(case=self.case)
        link = reverse(
            "phone:conversation_detail",
            args=(self.case.pk, pair.first_person_id, pair.second_person_id),
        )
        target = late.occurred_at.date().isoformat()
        self.assertContains(
            page, f"{link}?tab=daily&amp;report_day={target}#daily-{target}"
        )
        reader = self.client.get(link, {"tab": "daily", "report_day": target})
        self.assertEqual(reader.context["page_obj"].number, 2)
        self.assertContains(reader, f'id="daily-{target}"')

    def test_disabling_daily_reports_stops_requests_without_changing_other_ai(self):
        self.message(body="X" * 9_000)
        self.message(body="Y" * 9_000)
        self.approve()

        def disable_during_request(request, **kwargs):
            self.case.daily_reports_enabled = False
            self.case.save(update_fields=["daily_reports_enabled"])
            return self.provider(request, **kwargs)

        with patch("core.analysis.gateway.build_opener") as build:
            build.return_value.open.side_effect = disable_during_request
            self.drain()
            self.assertEqual(build.return_value.open.call_count, 1)
        self.assertTrue(self.case.external_ai_enabled)
        row = daily_overview(self.case, self.person, self.correspondent, 1)["page_obj"][
            0
        ]
        self.assertEqual((row["first_count"], row["status"]), (2, "unavailable"))

    def test_new_messages_and_archive_only_refresh_changed_days(self):
        original = self.message()
        later = self.message(LATER_DAY)
        self.approve()
        with patch("core.analysis.gateway.build_opener") as build:
            build.return_value.open.side_effect = self.provider
            self.drain()
            saved = DailyConversationReport.objects.get(day=FIRST_DAY, current=True)
            unaffected = DailyConversationReport.objects.get(
                day=LATER_DAY, current=True
            )

            addition = self.message(sender=self.correspondent, recipient=self.person)
            start_added_evidence_analysis(
                self.users["owner"], self.case.pk, "text-message", addition.pk
            )
            page = daily_overview(self.case, self.person, self.correspondent, 1)[
                "page_obj"
            ]
            self.assertEqual(page.object_list[0]["status"], "updating")
            self.drain()

            saved.refresh_from_db()
            self.assertFalse(saved.current)
            updated = DailyConversationReport.objects.get(day=FIRST_DAY, current=True)
            self.assertCountEqual(
                updated.source_ids, [str(original.pk), str(addition.pk)]
            )
            self.assertEqual(build.return_value.open.call_count, 3)
            self.assertTrue(
                DailyConversationReport.objects.get(pk=unaffected.pk).current
            )

            set_evidence_archive(
                self.users["owner"],
                self.case.pk,
                "text-message",
                later.pk,
                archived=True,
            )
            self.drain()
            self.assertFalse(
                DailyConversationReport.objects.get(pk=unaffected.pk).current
            )
            self.assertFalse(
                DailyConversationReport.objects.filter(
                    day=LATER_DAY, current=True
                ).exists()
            )

            set_evidence_archive(
                self.users["owner"],
                self.case.pk,
                "text-message",
                later.pk,
                archived=False,
            )
            self.drain()
            self.assertTrue(
                DailyConversationReport.objects.get(pk=unaffected.pk).current
            )
            self.assertEqual(build.return_value.open.call_count, 3)

    def test_retry_preserves_one_report_and_records_new_attempt(self):
        self.message()
        self.approve()
        with patch("core.analysis.gateway.build_opener") as build:
            build.return_value.open.side_effect = URLError("Synthetic failure")
            self.drain()
            report = DailyConversationReport.objects.get(current=True)
            self.assertEqual(report.status, "failed")
            self.assertEqual(report.result, {"reason": "gateway_unavailable"})
            self.assertTrue(
                retry_daily_analysis(
                    self.users["editor"],
                    self.case.pk,
                    self.person,
                    self.correspondent,
                    FIRST_DAY,
                )
            )
            build.return_value.open.side_effect = self.provider
            self.drain()

        report.refresh_from_db()
        self.assertEqual(report.status, "complete")
        self.assertEqual(report.attempt, 2)
        self.assertEqual(DailyConversationReport.objects.count(), 1)
        self.assertCountEqual(
            report.gateway_requests.values_list("status", flat=True),
            ["unavailable", "complete"],
        )

    def test_revocation_during_first_request_stops_any_further_requests(self):
        self.message(body="Pickup at six." + "x" * 9_000)
        self.message(body="I will be there." + "y" * 9_000)
        self.approve()

        def revoke_during_request(request, **kwargs):
            revoke_case_execution(self.case)
            return self.provider(request, **kwargs)

        with patch("core.analysis.gateway.build_opener") as build:
            build.return_value.open.side_effect = revoke_during_request
            self.drain()
            self.assertEqual(build.return_value.open.call_count, 1)
        report = DailyConversationReport.objects.get(current=True)
        self.assertNotEqual(report.status, "complete")
        self.assertNotIn("summary", report.result)

    def test_archive_during_inference_discards_outdated_output(self):
        removed = self.message(body="Pickup at six." + "x" * 9_000)
        retained = self.message(body="I will be there." + "y" * 9_000)
        self.approve()

        with patch("core.analysis.gateway.build_opener") as build:

            def archive_on_first_request(request, **kwargs):
                if build.return_value.open.call_count == 1:
                    set_evidence_archive(
                        self.users["owner"],
                        self.case.pk,
                        "text-message",
                        removed.pk,
                        archived=True,
                    )
                return self.provider(request, **kwargs)

            build.return_value.open.side_effect = archive_on_first_request
            self.drain()
            self.assertEqual(build.return_value.open.call_count, 2)

        archived = DailyConversationReport.objects.get(current=False)
        self.assertEqual(archived.result, {"reason": "daily_sources_changed"})
        current = DailyConversationReport.objects.get(current=True)
        self.assertEqual(current.status, "complete")
        self.assertEqual(current.source_ids, [str(retained.pk)])

    def test_deleting_an_export_includes_all_day_versions_and_usage_in_review(self):
        actor = self.users["owner"]
        actor.is_superuser = True
        actor.save(update_fields=["is_superuser"])
        exported_message = self.message()
        original = self.export_source(exported_message)
        self.message(LATER_DAY)
        self.approve()
        with patch("core.analysis.gateway.build_opener") as build:
            build.return_value.open.side_effect = self.provider
            self.drain()
            self.message(body="May I bring the receipt too?")
            wake_case_daily_analysis(self.case.pk)
            self.drain()

        removed_reports = list(
            DailyConversationReport.objects.filter(day=FIRST_DAY).values_list(
                "pk", flat=True
            )
        )
        removed_usage = list(
            GatewayRequest.objects.filter(
                daily_report_id__in=removed_reports
            ).values_list("pk", flat=True)
        )
        self.assertEqual(len(removed_reports), 2)
        self.assertEqual(len(removed_usage), 2)

        first_person_id, second_person_id = sorted(
            (self.person.pk, self.correspondent.pk)
        )
        foreign_pair = ConversationPairRevision.objects.create(
            case=self.other_case,
            first_person_id=first_person_id,
            second_person_id=second_person_id,
        )
        corrupted = DailyConversationReport.objects.create(
            case=self.other_case,
            pair=foreign_pair,
            day=FIRST_DAY,
            configuration="test",
            digest="a" * 64,
            source_count=1,
            source_ids=[str(exported_message.pk)],
        )
        blocked = plan_deletion(original, "document")
        self.assertEqual(blocked.blocker, CASE_CONFLICT)
        self.assertEqual(blocked.entries, [])
        DailyConversationReport.objects.filter(pk=corrupted.pk).update(case=self.case)
        blocked = plan_deletion(original, "document")
        self.assertEqual(blocked.blocker, CASE_CONFLICT)
        self.assertEqual(blocked.entries, [])
        corrupted.delete()

        plan = plan_deletion(original, "document")
        self.assertFalse(plan.blocker)
        reviewed_ids = {
            row["id"] for row in plan.entries if row["action"] == "Delete record"
        }
        self.assertTrue(
            {str(pk) for pk in removed_reports + removed_usage} <= reviewed_ids
        )
        self.assertIn(str(exported_message.pk), reviewed_ids)
        execute_deletion(plan, actor)

        self.assertFalse(
            DailyConversationReport.objects.filter(pk__in=removed_reports).exists()
        )
        self.assertFalse(GatewayRequest.objects.filter(pk__in=removed_usage).exists())
        self.assertFalse(
            TextMessageEvidence.objects.filter(pk=exported_message.pk).exists()
        )
        self.assertTrue(
            DailyConversationReport.objects.filter(day=LATER_DAY, current=True).exists()
        )

    def test_watchdog_recovers_an_interrupted_delivery_for_retry(self):
        self.message()
        self.approve()
        preparation = self.ready().get()
        self.assertEqual(preparation.queue_name, "default")
        execute_delivery(preparation.pk)
        abandoned = self.ready().get(task_path=generate_daily_report.module_path)
        self.assertEqual(abandoned.queue_name, "analysis")
        TaskDelivery.objects.filter(pk=abandoned.pk).update(
            status=TaskStatus.RUNNING, started_at=timezone.now()
        )
        report = DailyConversationReport.objects.get()
        self.assertEqual(report.status, "queued")

        now = timezone.now()
        DailyConversationReport.objects.filter(pk=report.pk).update(
            updated_at=now - DELIVERY_LEASE - timedelta(seconds=1)
        )
        TaskDelivery.objects.filter(
            task_path=prepare_daily_reports.module_path, run_after__gt=now
        ).update(run_after=now)
        self.drain()

        report.refresh_from_db()
        self.assertEqual(report.status, "failed")
        self.assertEqual(report.result, {"reason": "delivery_interrupted"})
        self.assertTrue(
            retry_daily_analysis(
                self.users["owner"],
                self.case.pk,
                self.person,
                self.correspondent,
                FIRST_DAY,
            )
        )
        with patch("core.analysis.gateway.build_opener") as build:
            build.return_value.open.side_effect = self.provider
            self.drain()
            self.assertEqual(build.return_value.open.call_count, 1)

        report.refresh_from_db()
        self.assertEqual(report.status, "complete")
        self.assertEqual(report.attempt, 2)

    def test_retirement_before_publication_needs_a_fresh_result(self):
        self.message()
        self.approve()
        with (
            patch("core.analysis.gateway.build_opener") as build,
            patch("phone.daily_tasks.analyze_day") as inference,
        ):
            build.return_value.open.side_effect = self.provider

            def retire_after_analysis(sources, *, infer):
                result = analyze_day(sources, infer=infer)
                if inference.call_count == 1:
                    DailyConversationReport.objects.filter(case=self.case).update(
                        current=False
                    )
                    ConversationPairRevision.objects.filter(case=self.case).update(
                        daily_complete=False
                    )
                return result

            inference.side_effect = retire_after_analysis
            self.drain()
            self.assertEqual(build.return_value.open.call_count, 2)

        report = DailyConversationReport.objects.get()
        self.assertTrue(report.current)
        self.assertEqual(report.status, "complete")
        self.assertEqual(report.attempt, 2)
        self.assertIn("discussed a pickup", report.result["summary"])
