"""An editor's review covers the routes shown at the point of submission."""

import re
from unittest.mock import patch
from uuid import uuid4

from django.test import TestCase, override_settings
from django.urls import reverse

from cases.analysis_settings import change_ai_settings
from cases.forms import CaseAISettingsForm
from core.analysis.tests.test_gateway import CONFIG
from core.case_search.tests.fixtures import CONFIG as SEARCH_CONFIG
from core.models import AnalysisRun, CaseAnalysisBatch
from core.tests.testing import EvidenceViewTestMixin
from text.models import TextEvidence


@override_settings(PANDECT_AI_GATEWAY=CONFIG)
class TransferReviewTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.login("editor")
        self.note = self.text()
        self.manual = reverse("core:analysis:create", args=[self.case.pk])
        self.bulk = reverse("core:analysis:reprocess", args=[self.case.pk])
        self.single = reverse(
            "core:analysis:process_evidence", args=[self.case.pk, "text", self.note.pk]
        )
        self.method = {"operation": "text_topics"}
        self.selection = self.method | {
            "submission_id": uuid4(),
            "sources": [f"text:{self.note.pk}"],
        }
        self.types = {"submission_id": uuid4(), "evidence_types": ["text"]}

    def switch(self, action):
        result = change_ai_settings(
            self.users["owner"],
            self.case.pk,
            {
                "action": action,
                "confirmation": CaseAISettingsForm(
                    case=self.case
                ).expected_confirmation,
            },
        )
        self.assertEqual(result.outcome, "saved")
        self.case = result.case

    def token(self, response):
        match = re.search(rb'name="route_token" value="([a-f0-9]+)"', response.content)
        self.assertIsNotNone(match)
        return match[1].decode()

    def test_enabling_services_requires_fresh_review_and_keeps_selections(self):
        self.switch("disable")
        for page in (
            self.client.get(self.manual, self.method),
            self.client.get(self.bulk),
            self.client.get(self.url("detail", self.note)),
        ):
            self.assertNotContains(page, 'name="route_token"')
        self.switch("enable")
        single = {"submission_id": uuid4()}
        pages = []
        for url, payload, field in (
            (self.manual, self.selection, "sources"),
            (self.bulk, self.types, "evidence_types"),
            (self.single, single, None),
        ):
            response = self.client.post(url, payload)
            self.assertContains(
                response, "Review the destinations", status_code=200 if field else 400
            )
            if field:
                self.assertEqual(
                    response.context["form"][field].value(), payload[field]
                )
            pages.append((url, payload | {"route_token": self.token(response)}))
        self.assertFalse(AnalysisRun.objects.exists())
        self.assertFalse(CaseAnalysisBatch.objects.exists())
        for url, payload in pages:
            self.assertEqual(self.client.post(url, payload).status_code, 302)
        self.assertEqual(AnalysisRun.objects.count(), 2)
        self.assertEqual(
            AnalysisRun.objects.filter(external_processing=True).count(), 1
        )
        self.switch("disable")
        for url, payload in pages:
            self.assertEqual(self.client.post(url, payload).status_code, 302)
        self.assertEqual(CaseAnalysisBatch.objects.count(), 3)
        self.assertEqual(AnalysisRun.objects.count(), 2)

    def test_policy_changed_while_waiting_for_the_lock_refreshes_the_notice(self):
        self.switch("disable")
        paused = self.case
        self.switch("enable")
        # The form started rendering from an earlier case snapshot. The
        # transaction that queues work reads the current row under the lock.
        for view, url, data, status in (
            ("submission_views", self.manual, self.selection, 200),
            ("reprocessing_views", self.bulk, self.types, 200),
            ("reprocessing_views", self.single, {"submission_id": uuid4()}, 400),
        ):
            with (
                self.subTest(url=url),
                patch(
                    f"core.analysis.{view}.get_case",
                    side_effect=[paused, self.case],
                ),
            ):
                response = self.client.post(url, data)
                self.assertContains(
                    response, "Review the destinations", status_code=status
                )
                self.assertContains(response, "Cloudflare", status_code=status)
                self.token(response)
        self.assertFalse(AnalysisRun.objects.exists())
        self.assertFalse(CaseAnalysisBatch.objects.exists())

    def test_tokens_are_bound_to_editor_recipient_method_and_policy_revision(self):
        manual = self.selection | {
            "route_token": self.token(self.client.get(self.manual, self.method))
        }
        bulk = self.types | {"route_token": self.token(self.client.get(self.bulk))}
        requests = ((self.manual, manual), (self.bulk, bulk))
        self.login("owner")
        for url, data in requests:
            self.assertContains(self.client.post(url, data), "Review the destinations")
        self.login("editor")
        self.assertContains(
            self.client.post(self.manual, manual | {"operation": "content_events"}),
            "Review the destinations",
        )
        with self.settings(PANDECT_AI_GATEWAY=CONFIG | {"gateway": "other-gateway"}):
            for url, data in requests:
                self.assertContains(
                    self.client.post(url, data), "Review the destinations"
                )
        self.switch("disable")
        self.switch("enable")
        for url, data in requests:
            self.assertContains(self.client.post(url, data), "Review the destinations")
        self.assertFalse(CaseAnalysisBatch.objects.exists())
        self.assertFalse(AnalysisRun.objects.exists())
        self.switch("disable")
        for url, data in requests:
            self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertFalse(AnalysisRun.objects.get().external_processing)
        self.assertEqual(
            CaseAnalysisBatch.objects.get(scope__type="reprocess").scope["executions"],
            {},
        )

    @override_settings(PANDECT_AI_GATEWAY={}, PANDECT_CLOUDFLARE_SEARCH=SEARCH_CONFIG)
    def test_search_only_transfers_bind_the_reviewed_case_index(self):
        page = self.client.get(self.url("detail", self.note))
        self.assertContains(page, "up to eight words to the case index")
        data = {"submission_id": uuid4(), "route_token": self.token(page)}
        with self.settings(
            PANDECT_CLOUDFLARE_SEARCH=SEARCH_CONFIG | {"namespace": "other"}
        ):
            response = self.client.post(self.single, data)
            self.assertContains(response, "Review the destinations", status_code=400)
            self.assertFalse(CaseAnalysisBatch.objects.exists())
            data["route_token"] = self.token(response)
            self.assertEqual(self.client.post(self.single, data).status_code, 302)
        self.assertEqual(CaseAnalysisBatch.objects.count(), 1)

    def test_reviewing_one_original_does_not_authorize_another(self):
        page = self.client.get(self.url("detail", self.note))
        data = {"submission_id": uuid4(), "route_token": self.token(page)}
        other = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["editor"],
            title="Other",
            body="Another note",
        )
        other_url = reverse(
            "core:analysis:process_evidence", args=[self.case.pk, "text", other.pk]
        )
        self.assertContains(
            self.client.post(other_url, data),
            "Review the destinations",
            status_code=400,
        )
        self.assertFalse(CaseAnalysisBatch.objects.exists())
        self.assertEqual(self.client.post(self.single, data).status_code, 302)
