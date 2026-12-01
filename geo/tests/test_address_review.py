"""Trip address acknowledgement and retained details are case-scoped."""

from unittest.mock import patch

from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from cases.models import CaseMembership
from core.analysis.services import start_run
from core.analysis.source_resolution import resolve_inputs
from core.analysis.worker import process_run
from core.case_search import lifecycle, material
from core.case_search.tests.fixtures import indexed
from core.evidence.deletion import CASE_CONFLICT, plan_deletion
from core.evidence_chat.analysis_reports import read_analysis_material
from core.models import HostedSearchIndex, HostedSearchSource
from geo.analysis.external.geocoding import Geocoder
from geo.assessment_models import TripAddressAssessment, TripAddressAssessmentSource
from geo.models import VehicleLocationEvidence
from geo.tests.test_map import SavedTripFixtures
from geo.tests.testing import LOCAL_GEOCODER
from text.analysis.synthesis import records_for_selection


@override_settings(**LOCAL_GEOCODER)
class TripAddressReviewTests(SavedTripFixtures, TestCase):
    def setUp(self):
        self.address_trip, observations = self.add_trip(addresses=True, minute=30)
        self.observation = observations[0]
        self.assessment = self.assess()
        self.processing = reverse("core:analysis:processing", args=[self.case.pk])
        self.detail = self.address_url("trip_address_review", self.assessment)
        self.mark = self.address_url("mark_trip_address_reviewed", self.assessment)

    def address_url(self, name, assessment):
        return reverse(f"geo:{name}", args=[self.case.pk, assessment.pk])

    def assess(self, *, outcome="flagged", register_revision=""):
        run, _ = start_run(
            self.owner,
            self.case.pk,
            "geocode_locations",
            [{"kind": "vehicle-location", "id": str(self.observation.pk)}],
            parameters={"reverse": False},
        )
        with patch.object(Geocoder, "lookup", return_value=[]):
            process_run(run.pk)
        run.refresh_from_db()
        self.assertEqual(run.status, "complete", run.error_code)
        assessment = TripAddressAssessment.objects.create(
            case=self.case,
            lookup=run.result,
            finding_index=0,
            method_version="1",
            register_revision=register_revision,
            outcome=outcome,
            reason="postal_disagrees" if outcome != "failed" else "retry_interrupted",
            position=[43.6, -79.4] if outcome == "flagged" else None,
            details={
                "original_address": self.observation.address,
                "register_postal_code": "Synthetic register value",
                "register_release": "2026-06-26",
            },
        )
        TripAddressAssessmentSource.objects.create(
            case=self.case,
            assessment=assessment,
            observation=self.observation,
            sha256=self.observation.sha256,
        )
        return assessment

    def test_mark_reviewed_only_removes_pending_item_and_keeps_first_receipt(self):
        self.client.force_login(self.editor)
        self.assertContains(self.client.get(self.processing), self.detail)
        comparison = self.client.get(self.detail)
        self.assertContains(comparison, "Synthetic register value")
        self.assertNotContains(comparison, "Register coordinates")
        self.assertNotContains(comparison, "Distance to compared geocoder point")
        self.assertNotContains(comparison, "Yukon licence")
        self.case.activity.refresh_from_db()
        previous_work = self.case.activity.work
        self.assertRedirects(self.client.post(self.mark), self.detail)
        self.case.activity.refresh_from_db()
        self.assertEqual(self.case.activity.work, previous_work + 1)
        self.assessment.refresh_from_db()
        review_time = self.assessment.reviewed_at
        self.assertIsNotNone(review_time)
        self.assertEqual(self.assessment.reviewed_by, self.editor)
        self.assertNotContains(self.client.get(self.processing), self.detail)
        self.assertContains(self.client.get(self.detail), "Marked reviewed")
        self.assertContains(self.client.get(self.detail), "View in trip")
        geometry = self.client.get(
            reverse("geo:trip_detail", args=[self.case.pk, self.address_trip.pk]),
            HTTP_ACCEPT="application/json",
        ).json()
        self.assertIsNone(geometry["positions"][0]["position"])
        self.assertEqual(geometry["positions"][0]["flag_position"], [43.6, -79.4])

        self.client.force_login(self.owner)
        self.assertRedirects(self.client.post(self.mark), self.detail)
        self.assessment.refresh_from_db()
        self.assertEqual(self.assessment.reviewed_at, review_time)
        self.assertEqual(self.assessment.reviewed_by, self.editor)
        self.assertEqual(self.assessment.outcome, "flagged")
        self.assertFalse(self.assessment.lookup.reviews.exists())

    def test_review_shows_register_point_provenance_and_zero_distance(self):
        self.assessment.details.update(
            register_position=[60.712345, -135.012345],
            register_distance_m=0,
            register_location_reference="10000000-0000-4000-8000-000000000001",
            register_attribution=(
                "Synthetic national address register release. "
                "Contains information licensed under the "
                "Open Government Licence – Yukon."
            ),
            register_province="YT",
        )
        self.assessment.save(update_fields=("details",))
        self.client.force_login(self.viewer)
        comparison = self.client.get(self.detail)
        self.assertContains(comparison, "Register coordinates (latitude, longitude)")
        self.assertContains(comparison, "60.712345, -135.012345")
        self.assertContains(comparison, "Distance to compared geocoder point")
        self.assertContains(comparison, "<dd>0 m</dd>", html=True)
        self.assertContains(comparison, "10000000-0000-4000-8000-000000000001")
        self.assertContains(comparison, "2026-06-26")
        self.assertContains(comparison, "Synthetic national address register release")
        self.assertContains(
            comparison,
            'href="https://yukon.ca/en/your-government/open-government/'
            'open-government-licence-yukon" rel="noreferrer"',
        )
        self.assertContains(comparison, "building, driveway, or road access")
        self.assertContains(comparison, "Open original geocoder result")

    def test_older_revision_cannot_clear_new_review_and_failed_stays_separate(self):
        current = self.assess(register_revision="new")
        self.client.force_login(self.owner)
        self.assertRedirects(self.client.post(self.mark), self.processing)
        current.refresh_from_db()
        self.assertIsNone(current.reviewed_at)
        self.assertContains(
            self.client.get(self.processing),
            self.address_url("trip_address_review", current),
        )
        failed = self.assess(outcome="failed")
        response = self.client.get(self.processing)
        self.assertContains(response, self.address_url("trip_address_review", failed))
        self.assertEqual(response.context["address_reviews"].paginator.count, 0)
        self.assertEqual(response.context["address_failures"].paginator.count, 1)

    def test_permissions_and_archiving(self):
        self.client.force_login(self.viewer)
        self.assertContains(self.client.get(self.detail), "Synthetic register value")
        self.assertNotContains(self.client.get(self.detail), "Mark reviewed")
        self.assertEqual(self.client.post(self.mark).status_code, 403)
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(self.detail).status_code, 404)
        self.assertEqual(self.client.post(self.mark).status_code, 404)
        foreign = reverse(
            "geo:mark_trip_address_reviewed", args=[self.other.pk, self.assessment.pk]
        )
        self.assertEqual(self.client.post(foreign).status_code, 404)

        self.client.force_login(self.editor)
        self.assertEqual(self.client.get(self.mark).status_code, 405)
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.editor)
        self.assertEqual(csrf_client.post(self.mark).status_code, 403)
        CaseMembership.objects.filter(case=self.case, user=self.editor).delete()
        self.assertEqual(self.client.post(self.mark).status_code, 404)

        VehicleLocationEvidence.objects.filter(pk=self.observation.pk).update(
            is_archived=True,
            archive_changed_by=self.owner,
            archive_changed_at=timezone.now(),
        )
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(self.detail).status_code, 404)
        self.assertNotContains(self.client.get(self.processing), self.detail)

    def test_local_comparison_never_enters_hosted_analysis_material(self):
        sentinel = "Synthetic register value"
        with indexed(self.case, ()):
            assessment = self.assess(register_revision="indexed-release")
            result = assessment.lookup
            index = HostedSearchIndex.objects.get(case_key=self.case.pk)
            sources = HostedSearchSource.objects.filter(index=index)
            incremental = sources.get(surface="report", source_key=result.pk)
            self.assertNotIn(sentinel, material.read(self.case, incremental).text)

            sources.delete()
            index.phase = 0
            index.cursor = None
            while index.phase < len(material.surfaces()):
                lifecycle.discover_sources(index, self.case)
            rebuilt = sources.get(surface="report", source_key=result.pk)
            self.assertNotIn(sentinel, material.read(self.case, rebuilt).text)

            chat_report = read_analysis_material(self.case, result.pk, 0, 1200)
            self.assertNotIn(sentinel, chat_report.text)
            records = records_for_selection(
                resolve_inputs(result.run, self.case),
                {
                    "question": "What did the address check return?",
                    "finding_refs": [{"result_id": str(result.pk), "item_index": 0}],
                },
            )
            self.assertIn("No geocode match", records[0]["text"])
            self.assertNotIn(sentinel, records[0]["text"])

    def test_deletion_inventory_includes_local_assessment_and_checks_case_links(self):
        plan = plan_deletion(self.observation, "vehicle-location")
        self.assertFalse(plan.blocker)
        entries = {entry["type"]: entry["id"] for entry in plan.entries}
        self.assertEqual(entries["Trip address assessment"], str(self.assessment.pk))
        self.assertEqual(
            entries["Trip address observation link"],
            str(self.assessment.sources.get().pk),
        )
        self.assessment.sources.update(case=self.other)
        self.assertEqual(
            plan_deletion(self.observation, "vehicle-location").blocker, CASE_CONFLICT
        )
