"""A weekly in-product digest belongs to one currently eligible recipient."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from allauth.account.models import EmailAddress
from django.core.files.base import ContentFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from cases.deletion import case_deletion_review
from cases.models import (
    BriefRevision,
    Case,
    CaseDigest,
    CaseMembership,
    DigestSubscription,
)
from cases.transfer_graph import capture
from core.analysis.catalogue import project_result
from core.analysis.operations import get_operation
from core.analysis.source_selection import snapshot_sources
from core.evidence.retention import set_evidence_archive
from core.models import (
    AnalysisFindingSource,
    AnalysisResult,
    AnalysisReview,
    AnalysisRun,
    TaskDelivery,
)
from core.task_delivery import TaskExecutionError, execute_delivery
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from phone.models import CommunicationContext, TextMessageEvidence
from socialmedia.models import SherlockScan
from text.models import TextEvidence

START = datetime(2025, 1, 1, 9, tzinfo=UTC)
MONDAY = datetime(2025, 1, 6, tzinfo=UTC)


class CaseDigestTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.viewer = self.users["viewer"]
        self.member = self.case.memberships.get(user=self.viewer)
        self.inbox = self.link("digests")
        self.offer = self.link("digest_offer", self.member.pk)
        self.options = {
            "recipient": str(self.viewer.pk),
            "weekday": "0",
            "topics": "both",
            "include_briefs": "on",
        }
        self.login("owner")

    def link(self, name, *parts):
        return reverse("cases:" + name, args=(self.case.pk, *parts))

    def offer_digest(self, **changes):
        self.login("owner")
        response = self.client.post(self.offer, self.options | changes)
        self.assertRedirects(response, self.inbox, fetch_redirect_response=False)
        return DigestSubscription.objects.get(case=self.case, recipient=self.viewer)

    def subscribe(self, **changes):
        plan = self.offer_digest(**changes)
        self.login("viewer")
        with patch("django.utils.timezone.now", return_value=START):
            response = self.client.post(
                self.link("digest_action", plan.pk), {"action": "accept"}
            )
        self.assertRedirects(response, self.inbox, fetch_redirect_response=False)
        plan.refresh_from_db()
        return plan

    def original(self, title, case=None):
        return TextEvidence.objects.create(
            case=case or self.case,
            uploaded_by=self.users["owner"],
            title=title,
            body="Fictional gate record",
        )

    def test_only_owner_selects_a_current_recipient_and_opt_in_belongs_to_them(self):
        for role, status in (("editor", 403), ("viewer", 403), ("outsider", 404)):
            self.login(role)
            self.assertEqual(
                self.client.post(self.offer, self.options).status_code, status
            )
        self.assertFalse(DigestSubscription.objects.exists())
        self.login("owner")
        alien = CaseMembership.objects.create(case=self.other_case, user=self.viewer)
        self.assertEqual(
            self.client.get(self.link("digest_offer", alien.pk)).status_code, 404
        )
        self.assertContains(
            self.client.post(self.offer, self.options | {"weekday": "8"}),
            "Select a valid choice",
        )
        plan = self.offer_digest()
        action = self.link("digest_action", plan.pk)
        self.assertEqual(
            self.client.post(action, {"action": "accept"}).status_code, 404
        )
        self.assertIsNone(plan.window_start)
        self.assertIsNone(plan.delivery_id)
        self.login("editor")
        self.assertEqual(self.client.post(action, {"action": "stop"}).status_code, 404)
        self.assertNotContains(self.client.get(self.inbox), self.viewer.username)
        self.login("viewer")
        self.assertContains(self.client.get(self.inbox), "Start my digests")
        self.assertEqual(self.client.get(action).status_code, 405)
        self.client.post(action, {"action": "decline"})
        self.assertFalse(DigestSubscription.objects.exists())
        self.assertEqual(
            self.client.post(action, {"action": "accept"}).status_code, 404
        )

    def test_weekly_cutoff_deduplicates_retries_and_follows_the_membership(self):
        plan = self.subscribe()
        self.assertEqual(plan.window_start, START)
        self.assertEqual(plan.delivery.run_after, MONDAY)
        self.client.post(self.link("digest_action", plan.pk), {"action": "accept"})
        self.assertEqual(
            TaskDelivery.objects.filter(task_path=plan.delivery.task_path).count(), 1
        )
        early = self.original("Before opt in")
        current = self.original("Gate six")
        late = self.original("Gate seven")
        self.original("Outside this case", case=self.other_case)
        TextEvidence.objects.filter(pk=early.pk).update(
            created_at=START - timedelta(microseconds=1)
        )
        TextEvidence.objects.filter(pk=current.pk).update(created_at=START)
        TextEvidence.objects.filter(pk=late.pk).update(created_at=MONDAY)
        duplicate = TaskDelivery.objects.create(
            task_path=plan.delivery.task_path, args_kwargs=plan.delivery.args_kwargs
        )
        execute_delivery(plan.delivery_id)
        execute_delivery(duplicate.pk)
        first = CaseDigest.objects.get()
        self.assertEqual((first.starts_at, first.cutoff), (START, MONDAY))
        plan.refresh_from_db()
        self.assertEqual(plan.delivery.run_after, MONDAY + timedelta(days=7))
        url = self.link("digest", first.pk)
        response = self.client.get(url)
        self.assertContains(response, "Gate six")
        self.assertContains(response, self.url("detail", current))
        self.assertNotContains(response, "Gate seven")
        self.assertNotContains(response, "Before opt in")
        self.assertNotContains(response, "Outside this case")
        self.assertIn("no-store", response["Cache-Control"])
        for role in ("owner", "editor", "outsider"):
            self.login(role)
            self.assertEqual(self.client.get(url).status_code, 404)
        self.login("viewer")
        execute_delivery(plan.delivery_id)
        second = CaseDigest.objects.get(starts_at=MONDAY)
        self.assertContains(
            self.client.get(self.link("digest", second.pk)), "Gate seven"
        )
        self.member.delete()
        self.assertFalse(CaseDigest.objects.exists())
        CaseMembership.objects.create(case=self.case, user=self.viewer)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertFalse(DigestSubscription.objects.exists())

    def test_failed_successor_rolls_back_and_a_recipient_can_retry_once(self):
        plan = self.subscribe()
        with patch(
            "core.task_delivery.Task.enqueue",
            side_effect=RuntimeError("Synthetic fault"),
        ):
            with self.assertRaises(TaskExecutionError):
                execute_delivery(plan.delivery_id)
        self.assertFalse(CaseDigest.objects.exists())
        self.assertContains(self.client.get(self.inbox), "Delivery failed")
        action = self.link("digest_action", plan.pk)
        for _ in range(2):
            self.client.post(
                action, {"action": "retry", "delivery": str(plan.delivery_id)}
            )
        self.assertEqual(
            TaskDelivery.objects.filter(task_path=plan.delivery.task_path).count(), 2
        )
        plan.refresh_from_db()
        execute_delivery(plan.delivery_id)
        self.assertEqual(CaseDigest.objects.count(), 1)
        plan.refresh_from_db()
        self.client.post(action, {"action": "stop"})
        execute_delivery(plan.delivery_id)
        self.assertFalse(CaseDigest.objects.exists())
        self.assertFalse(DigestSubscription.objects.exists())

    def finding(self, source=None, *, kind="text"):
        source = source or self.original("Harbour ledger")
        inputs = snapshot_sources(self.case, [{"kind": kind, "id": source.pk}])
        run = AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.users["owner"],
            operation="entities",
            method_version=get_operation("entities").version,
            inputs=inputs,
            status="partial",
        )
        item = {
            "label": "Gate observation",
            "text": "Fictional note",
            "source_ids": [inputs[0]["id"]],
            "values": {},
        }
        result = AnalysisResult.objects.create(
            case=self.case, run=run, data={"items": [item]}
        )
        project_result(result)
        for decision in ("accepted", "rejected"):
            AnalysisReview.objects.create(
                case=self.case,
                reviewed_by=self.users["editor"],
                result=result,
                item_index=0,
                decision=decision,
                comment="Private justification",
            )
        return source, run

    def test_report_only_decisions_do_not_displace_reviewed_findings(self):
        plan = self.subscribe(topics="reviews")
        with patch("django.utils.timezone.now", return_value=START):
            _, reviewed = self.finding()
        with patch(
            "django.utils.timezone.now", return_value=START + timedelta(hours=1)
        ):
            report = AnalysisRun.objects.create(
                case=self.case,
                requested_by=self.users["editor"],
                operation="source_dependence",
                method_version=get_operation("source_dependence").version,
                status="complete",
                inputs=reviewed.inputs,
            )
            result = AnalysisResult.objects.create(
                case=self.case,
                run=report,
                data={"items": [{"label": "Report only", "report_only": True}]},
            )
            project_result(result)
            AnalysisReview.objects.bulk_create(
                [
                    AnalysisReview(
                        case=self.case,
                        reviewed_by=self.users["editor"],
                        result=result,
                        item_index=0,
                        decision="unresolved",
                    )
                    for _ in range(21)
                ]
            )
        execute_delivery(plan.delivery_id)
        issue = CaseDigest.objects.get()
        self.assertEqual(len(issue.reviews), 2)
        page = self.client.get(self.link("digest", issue.pk))
        self.assertContains(page, "Gate observation", count=2)
        self.assertNotContains(page, "Reviewed finding unavailable")

    def test_late_export_restoration_does_not_reveal_a_cited_message(self):
        plan = self.subscribe()
        owner = self.users["owner"]
        with patch("django.utils.timezone.now", return_value=START):
            document = DocumentEvidence.objects.create(
                case=self.case,
                uploaded_by=owner,
                title="Export",
                file=ContentFile(b"Message", name="export.csv"),
            )
            message = TextMessageEvidence.objects.create(
                case=self.case,
                uploaded_by=owner,
                sender=self.person,
                recipient=self.person,
                title="Harbour message",
                body="Message",
                occurred_at=START,
            )
            CommunicationContext.objects.create(
                case=self.case,
                message=message,
                source_document=document,
                source_sha256=document.sha256,
                source_row=1,
                source_start=0,
                source_end=7,
                parser_version="imessage-csv-v1",
                timezone="UTC",
                raw_sender="Sender",
            )
            self.finding(message, kind="text-message")
        execute_delivery(plan.delivery_id)
        detail = self.link("digest", CaseDigest.objects.get().pk)
        self.assertContains(self.client.get(detail), "Gate observation", count=2)
        for archived in (True, False):
            set_evidence_archive(
                owner, self.case.pk, "document", document.pk, archived=archived
            )
        page = self.client.get(detail)
        self.assertContains(page, "Original unavailable", count=2)
        self.assertContains(page, "Reviewed finding unavailable", count=2)
        self.assertNotContains(page, "Gate observation")

    def test_review_history_and_issued_brief_follow_verified_sources(self):
        plan = self.subscribe()
        with patch("django.utils.timezone.now", return_value=START):
            source, run = self.finding()
            AnalysisRun.objects.create(
                case=self.case,
                requested_by=self.users["editor"],
                operation="entities",
                method_version="1",
            )
            issued = BriefRevision.objects.create(
                case=self.case,
                title="Brief for the morning watch",
                number=1,
                author=self.users["editor"],
                cutoff=START.date(),
                reviewed_by=self.users["owner"],
                reviewed_at=START,
                conclusion="Synthetic conclusion",
            )
            BriefRevision.objects.create(
                case=self.case,
                title="Private pending revision",
                brief_id=issued.brief_id,
                number=2,
                author=self.users["editor"],
                cutoff=START.date(),
                conclusion="Not issued",
            )
        execute_delivery(plan.delivery_id)
        digest = CaseDigest.objects.get()
        self.assertEqual(len(digest.reviews), 2)
        self.assertEqual(digest.briefs, [str(issued.pk)])
        detail = self.link("digest", digest.pk)
        with patch(
            "core.case_search.cloudflare.request",
            side_effect=AssertionError("No remote search"),
        ):
            response = self.client.get(detail)
        self.assertContains(response, "Case work was still in progress")
        self.assertContains(response, "Gate observation", count=2)
        self.assertContains(response, "Partial analysis", count=2)
        self.assertContains(response, "Accepted")
        self.assertContains(response, "Rejected")
        self.assertContains(
            response, reverse("core:analysis:detail", args=[self.case.pk, run.pk])
        )
        self.assertContains(response, "Back to case digests")
        self.assertContains(response, self.link("brief_revision", issued.pk))
        self.assertLess(
            response.content.index(b"Gate observation"),
            response.content.index(b"Brief for the morning watch"),
        )
        self.assertNotContains(response, "Private pending revision")
        self.assertNotContains(response, "Private justification")
        self.assertNotIn("Harbour ledger", str(digest.evidence))
        AnalysisFindingSource.objects.filter(case=self.case).update(
            source_sha256="0" * 64
        )
        changed = self.client.get(detail)
        self.assertContains(changed, "Reviewed finding unavailable", count=2)
        self.assertNotContains(changed, "Gate observation")
        set_evidence_archive(
            self.users["owner"], self.case.pk, "text", source.pk, archived=True
        )
        archived = self.client.get(detail)
        self.assertContains(archived, "Original unavailable")
        self.assertNotContains(archived, "Harbour ledger")
        self.assertNotContains(archived, "Delivery failed")
        set_evidence_archive(
            self.users["owner"], self.case.pk, "text", source.pk, archived=False
        )
        self.assertContains(
            self.client.get(self.url("detail", source)), "Harbour ledger"
        )
        self.assertContains(self.client.get(detail), "Original unavailable")

    def test_only_selected_topics_and_current_case_survive_a_limited_window(self):
        plan = self.subscribe(topics="evidence", include_briefs="")
        with patch("django.utils.timezone.now", return_value=START):
            self.finding()
            originals = [self.original(f"Observation {k}") for k in range(25)]
            other = self.original("Foreign gate code", case=self.other_case)
        execute_delivery(plan.delivery_id)
        issue = CaseDigest.objects.get()
        self.assertEqual(len(issue.evidence), 21)
        self.assertEqual(issue.reviews, [])
        detail = self.link("digest", issue.pk)
        page = self.client.get(detail)
        self.assertContains(page, "Showing the newest 20")
        self.assertNotContains(page, "Reviewed findings")
        self.assertNotContains(page, "Issued case briefs")
        self.assertNotContains(page, "Foreign gate code")
        original = originals[0]
        CaseDigest.objects.filter(pk=issue.pk).update(
            evidence=[["text", str(original.pk)], ["text", str(other.pk)]]
        )
        TextEvidence.objects.filter(pk=original.pk).delete()
        page = self.client.get(detail)
        self.assertContains(page, "Original unavailable", count=2)
        self.assertNotContains(page, "Foreign gate code")

    def test_owner_can_subscribe_without_sharing_stored_history_or_exporting_it(self):
        before, token = case_deletion_review(self.case)
        with patch("django.utils.timezone.now", return_value=START):
            self.client.post(
                self.link("digest_setup"), self.options | {"topics": "reviews"}
            )
            self.finding()
        plan = DigestSubscription.objects.get()
        self.assertEqual(plan.recipient, self.users["owner"])
        self.assertIsNone(plan.membership)
        execute_delivery(plan.delivery_id)
        issue = CaseDigest.objects.get()
        self.assertEqual(issue.evidence, [])
        response = self.client.get(self.link("digest", issue.pk))
        self.assertNotContains(response, "New evidence")
        self.assertContains(response, "Gate observation")
        counts, latest = case_deletion_review(self.case)
        self.assertEqual(counts["subscription_count"], 1)
        self.assertEqual(counts["digest_count"], 1)
        self.assertNotEqual(token, latest)
        graph, _ = capture(self.case)
        self.assertNotIn("cases.casedigest", graph["records"])
        self.assertNotIn("cases.digestsubscription", graph["records"])
        self.assertNotIn(str(plan.pk), str(graph))

    def test_losing_verification_or_stopping_during_preparation_blocks_publication(
        self,
    ):
        from cases import digests

        plan = self.subscribe()
        EmailAddress.objects.filter(user=self.viewer).update(verified=False)
        execute_delivery(plan.delivery_id)
        self.assertFalse(CaseDigest.objects.exists())
        EmailAddress.objects.filter(user=self.viewer).update(verified=True)
        self.client.post(
            self.link("digest_action", plan.pk),
            {"action": "retry", "delivery": str(plan.delivery_id)},
        )
        plan.refresh_from_db()
        snapshot = digests._snapshot

        def stop(*args):
            issue = snapshot(*args)
            self.member.delete()
            return issue

        with patch.object(digests, "_snapshot", side_effect=stop):
            execute_delivery(plan.delivery_id)
        self.assertFalse(DigestSubscription.objects.exists())
        self.assertFalse(CaseDigest.objects.exists())

    def test_consent_changes_recheck_verification_after_waiting_for_the_case_lock(self):
        from cases import permissions

        plan = self.subscribe()
        execute_delivery(plan.delivery_id)
        locked_case = permissions.get_case_with_role

        def revoke(user, *args, **kwargs):
            result = locked_case(user, *args, **kwargs)
            if kwargs.get("lock"):
                EmailAddress.objects.filter(user=user).update(verified=False)
            return result

        with patch.object(permissions, "get_case_with_role", side_effect=revoke):
            self.assertEqual(
                self.client.post(
                    self.link("digest_action", plan.pk), {"action": "stop"}
                ).status_code,
                403,
            )
            self.login("owner")
            self.assertEqual(self.client.post(self.offer, {}).status_code, 403)
        self.assertTrue(CaseDigest.objects.filter(subscription=plan).exists())

    def test_old_decline_cannot_erase_an_accepted_subscription(self):
        plan = self.subscribe()
        execute_delivery(plan.delivery_id)
        # A second tab still shows the original offer.
        response = self.client.post(
            self.link("digest_action", plan.pk), {"action": "decline"}
        )
        self.assertRedirects(response, self.inbox)
        self.assertEqual(CaseDigest.objects.count(), 1)
        self.login("owner")
        self.client.post(self.link("digest_action", plan.pk), {"action": "stop"})
        self.assertFalse(CaseDigest.objects.exists())
        replacement = self.offer_digest()
        self.assertIsNone(replacement.window_start)
        self.assertNotEqual(plan.pk, replacement.pk)

    def test_overdue_dispatch_has_a_bounded_retry_and_can_arrive_out_of_order(self):
        plan = self.subscribe()
        url = self.link("digest_action", plan.pk)
        delivery = plan.delivery_id
        TaskDelivery.objects.filter(pk=delivery).update(enqueued_at=START)
        self.assertContains(self.client.get(self.inbox), "Delivery is overdue")
        self.client.post(url, {"action": "retry", "delivery": str(delivery)})
        plan.refresh_from_db()
        retry = plan.delivery_id
        self.assertNotEqual(retry, delivery)
        self.client.post(url, {"action": "retry", "delivery": str(retry)})
        plan.refresh_from_db()
        self.assertEqual(plan.delivery_id, retry)
        execute_delivery(retry)
        execute_delivery(delivery)
        self.assertEqual(CaseDigest.objects.count(), 1)
        plan.refresh_from_db()
        self.assertEqual(plan.window_start, MONDAY)
        self.assertEqual(plan.delivery.run_after, MONDAY + timedelta(days=7))

    def test_an_owner_losing_access_between_collection_and_publication_stops_work(self):
        from cases import digests

        plan = self.subscribe()
        snapshot = digests._snapshot

        def suspend(*args):
            digest = snapshot(*args)
            owner = self.users["owner"]
            owner.is_active = False
            owner.save(update_fields=["is_active"])
            return digest

        with patch.object(digests, "_snapshot", side_effect=suspend):
            execute_delivery(plan.delivery_id)
        self.assertFalse(CaseDigest.objects.exists())
        self.assertContains(self.client.get(self.inbox), "Delivery failed")
        plan.refresh_from_db()
        self.assertEqual(plan.window_start, START)

    def test_case_deletion_rechecks_digest_inventory_and_retired_delivery_is_harmless(
        self,
    ):
        plan = self.subscribe()
        self.login("owner")
        url = self.link("case_delete")
        old = self.client.get(url).context["revision"]
        execute_delivery(plan.delivery_id)
        plan.refresh_from_db()
        stale = self.client.post(url, {"confirm": "on", "revision": old})
        self.assertContains(stale, "Review the current inventory", status_code=409)
        self.assertContains(stale, "Case digests", status_code=409)
        self.assertNotEqual(stale.context["revision"], old)
        response = self.client.post(
            url, {"confirm": "on", "revision": stale.context["revision"]}
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Case.objects.filter(pk=self.case.pk).exists())
        self.assertFalse(CaseDigest.objects.exists())
        execute_delivery(plan.delivery_id)
        self.assertFalse(DigestSubscription.objects.exists())

    def test_explicit_weekday_is_utc_and_a_future_window_cannot_be_opened_early(self):
        from cases.digests import next_cutoff, publish_digest

        plan = self.subscribe(weekday=START.weekday())
        self.assertEqual(next_cutoff(plan), START.replace(hour=0) + timedelta(days=7))
        with patch("django.utils.timezone.now", return_value=START):
            publish_digest.call(str(plan.pk), START.isoformat())
        self.assertFalse(CaseDigest.objects.exists())
        execute_delivery(plan.delivery_id)
        self.assertEqual(CaseDigest.objects.count(), 1)
        plan.refresh_from_db()
        self.assertEqual(next_cutoff(plan), START.replace(hour=0) + timedelta(days=14))

    def test_shared_work_is_reported_without_contacting_a_provider(self):
        plan = self.subscribe()
        # Only a stored queue record. No lookup is submitted.
        SherlockScan.objects.create(
            person=self.person,
            requested_by=self.users["editor"],
            username="watch_example",
            expires_at=timezone.now() + timedelta(minutes=5),
        )
        before = TaskDelivery.objects.count()
        execute_delivery(plan.delivery_id)
        self.assertEqual(TaskDelivery.objects.count(), before + 1)
        response = self.client.get(self.link("digest", CaseDigest.objects.get().pk))
        self.assertContains(response, "Case work was still in progress")
        self.assertNotContains(response, "watch_example")
