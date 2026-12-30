"""Trip address acknowledgement and retained details are case-scoped."""

from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from cases.models import CaseMembership
from core.analysis.navigation import finding_url
from core.analysis.services import start_run
from core.analysis.source_resolution import resolve_inputs
from core.analysis.worker import process_run
from core.case_search import lifecycle, material
from core.case_search.tests.fixtures import indexed
from core.evidence.deletion import plan_deletion
from core.evidence.deletion_plan import CASE_CONFLICT
from core.evidence.retention import set_evidence_archive
from core.evidence_chat.analysis_reports import read_analysis_material
from core.models import HostedSearchIndex, HostedSearchSource
from document.models import DocumentEvidence
from geo.address_assessments import _assess
from geo.address_register import RegisterResult
from geo.address_review_views import trip_address_review_url
from geo.analysis.external.geocoding import Geocoder
from geo.assessment_models import TripAddressAssessment, TripAddressAssessmentSource
from geo.models import (
    VehicleLocationEvidence,
    VehicleLocationGpsLink,
    VehicleLocationImport,
)
from geo.tests.test_map import SavedTripFixtures
from geo.tests.testing import LOCAL_GEOCODER
from geo.trip_geometry import source_positions
from geo.trip_jobs import _snapshot
from geo.trip_models import VehicleTripInput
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

    def assess(self, *, outcome="flagged", register_revision="", candidates=()):
        run, _ = start_run(
            self.owner,
            self.case.pk,
            "geocode_locations",
            [{"kind": "vehicle-location", "id": str(self.observation.pk)}],
            parameters={"reverse": False},
        )
        with patch.object(Geocoder, "lookup", return_value=candidates):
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

    def test_linked_mitrail_gps_replaces_address_review_until_source_archived(self):
        with TemporaryDirectory() as directory, self.settings(MEDIA_ROOT=directory):
            original = DocumentEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                title="Original location export",
                file=SimpleUploadedFile("original.csv", b"Address\nSynthetic road\n"),
            )
            batch = VehicleLocationImport.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                document=original,
                timezone="America/Toronto",
                status="complete",
                completed_at=timezone.now(),
            )
            trip, observations = self.add_trip(
                addresses=True, minute=70, import_batch=batch
            )
            self.observation = observations[0]
            original_digest = self.observation.sha256
            assessment = self.assess()
            review = self.address_url("trip_address_review", assessment)
            trip_url = reverse("geo:trip_detail", args=(self.case.pk, trip.pk))
            observation_url = reverse(
                "core:evidence:detail",
                args=(self.case.pk, "vehicle-location", self.observation.pk),
            )
            source = DocumentEvidence.objects.create(
                case=self.case,
                uploaded_by=self.owner,
                title="miTrail GPS export",
                file=SimpleUploadedFile(
                    "history.csv", b"Latitude,Longitude\n43.66,-79.41\n"
                ),
            )
            source_url = reverse(
                "core:evidence:detail", args=(self.case.pk, "document", source.pk)
            )
            self.client.force_login(self.viewer)
            self.assertContains(self.client.get(self.processing), review)
            before = self.client.get(trip_url, HTTP_ACCEPT="application/json").json()
            self.assertEqual(before["positions"][0]["flag_position"], [43.6, -79.4])

            VehicleLocationGpsLink.objects.create(
                case=self.case,
                observation=self.observation,
                observation_sha256=original_digest,
                document=source,
                source_row=2,
                latitude="43.66",
                longitude="-79.41",
                timezone="America/Toronto",
                observation_time_offset_minutes=60,
            )
            with patch("geo.trip_reports.DAY_GEOMETRY_LIMIT", 2):
                day = self.client.get(self.url, {"mode": "day", "day": "2026-11-01"})
            day_trip = next(
                row for row in day.context["trips"] if row["id"] == str(trip.pk)
            )
            self.assertTrue(day_trip["endpoints_only"])
            self.assertEqual(day_trip["start"]["gps_url"], source_url)
            self.assertEqual(float(day_trip["start"]["latitude"]), 43.66)
            self.assertEqual(float(day_trip["start"]["longitude"]), -79.41)
            self.assertContains(day, f'href="{source_url}">miTrail GPS CSV row 2</a>')
            now = self.client.get(trip_url, HTTP_ACCEPT="application/json").json()
            self.assertNotEqual(now["revision"], before["revision"])
            self.assertEqual(now["positions"][0]["position"], [43.66, -79.41])
            self.assertEqual(now["positions"][0]["kind"], "reported")
            self.assertIsNone(now["positions"][0]["flag_position"])
            self.assertContains(self.client.get(trip_url), "miTrail CSV row 2")
            details = self.client.get(observation_url, {"info": "1"})
            self.assertContains(details, "Reported miTrail GPS coordinates")
            self.assertContains(details, f'href="{source_url}">miTrail CSV row 2</a>')
            self.assertContains(
                details,
                "+60 minutes applied when matching Created Time and Received Time.",
            )
            self.assertNotContains(self.client.get(self.processing), review)
            self.assertEqual(self.client.get(review).status_code, 200)
            self.observation.refresh_from_db()
            self.assertIsNone(self.observation.latitude)
            self.assertEqual(self.observation.sha256, original_digest)

            self.client.force_login(self.outsider)
            self.assertEqual(self.client.get(observation_url).status_code, 404)
            self.assertEqual(self.client.get(source_url).status_code, 404)
            set_evidence_archive(
                self.owner, self.case.pk, "document", source.pk, archived=True
            )
            self.client.force_login(self.viewer)
            after = self.client.get(trip_url, HTTP_ACCEPT="application/json").json()
            self.assertNotEqual(after["revision"], now["revision"])
            self.assertEqual(after["positions"][0]["flag_position"], [43.6, -79.4])
            self.assertContains(self.client.get(self.processing), review)
            self.assertNotContains(
                self.client.get(observation_url), "Reported miTrail GPS coordinates"
            )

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

    def test_register_match_and_point_have_distinct_levels(self):
        self.client.force_login(self.viewer)
        address = "18 Oak Street, Example Quay, ON"
        shared = RegisterResult(
            "ambiguous",
            release="2026-06-26",
            revision="v1",
            location_reference="building",
            latitude=43.65,
            longitude=-79.38,
        )
        for literal, result, match, location in (
            (
                f"Unit 2, {address}",
                RegisterResult(
                    "matched",
                    release=shared.release,
                    revision="v1",
                    reference="address-2",
                    location_reference="building",
                    latitude=shared.latitude,
                    longitude=shared.longitude,
                ),
                "Civic address and unit 2",
                "Building or access estimate",
            ),
            (address, shared, "Shared location only", "Building or access estimate"),
            (
                f"Unit 9, {address}",
                RegisterResult("no_match", release=shared.release, revision="v1"),
                "No confirmation for unit 9 in this saved check",
                "No register point",
            ),
        ):
            with (
                self.subTest(literal=literal),
                patch(
                    "geo.address_assessments.lookup_address", return_value=result
                ) as lookup,
            ):
                outcome, reason, point, _, details = _assess(
                    literal, [], register_version="v1", no_match=True
                )
                lookup.assert_called_once()
            self.assessment.outcome = outcome
            self.assessment.reason = reason
            self.assessment.position = point
            self.assessment.details = details
            self.assessment.save()
            with patch("geo.address_assessments.lookup_address") as lookup:
                response = self.client.get(self.detail)
                lookup.assert_not_called()
            self.assertContains(response, literal)
            self.assertContains(response, match)
            self.assertContains(response, location)

    def test_unsupported_description_keeps_a_gap(self):
        literal = "Oak Street between Elm and Pine"
        self.assessment.details = {"original_address": literal}
        self.assessment.position = None
        self.assessment.reason = "address_unsupported"
        self.assessment.outcome = "unmapped"
        self.assessment.save()
        self.client.force_login(self.viewer)
        response = self.client.get(self.detail)
        self.assertContains(response, literal)
        self.assertContains(response, "A street point alone cannot locate")
        self.assertNotContains(response, "Register coordinates")

    def test_address_review_returns_to_the_exact_observation_on_its_source_page(self):
        trip, observations = self.add_trip(count=51, addresses=True, minute=100)
        self.observation = observations[-1]
        assessment = self.assess()
        assessment_url = self.address_url("trip_address_review", assessment)
        filters = {
            "vehicle_id": str(self.vehicle.pk),
            "day": "2026-11-01",
            "view": "estimates",
            "page": "3",
            "findings_page": "2",
            "sources_page": "2",
        }
        origin = trip_address_review_url(
            self.case.pk, assessment.pk, trip.pk, self.observation.pk, filters
        )
        fragment = f"trip-observation-{self.observation.pk}"
        self.client.force_login(self.editor)
        direct = self.client.get(assessment_url)
        self.assertContains(direct, "Back to Processing")
        self.assertEqual(
            direct.context["source_rows"][0][1],
            reverse(
                "geo:trip_detail",
                args=[self.case.pk, trip.pk],
                query={"sources_page": 2},
                fragment=fragment,
            ),
        )
        response = self.client.get(origin)
        self.assertContains(response, "Back to trip")
        back_url = response.context["back_url"]
        parts = urlsplit(back_url)
        self.assertEqual(
            parts.path, reverse("geo:trip_detail", args=[self.case.pk, trip.pk])
        )
        self.assertEqual(parts.fragment, fragment)
        self.assertEqual(
            parse_qs(parts.query), {key: [value] for key, value in filters.items()}
        )
        self.assertEqual(response.context["source_rows"][0][1], back_url)
        follow = self.client.post(response.context["review_url"], follow=True)
        self.assertContains(follow, "Marked reviewed")
        self.assertEqual(follow.context["back_url"], back_url)
        trip_detail = self.client.get(back_url)
        self.assertEqual(trip_detail.context["source_page"].number, 2)
        self.assertContains(trip_detail, f'id="{fragment}"')

        invalid_origin = trip_address_review_url(
            self.case.pk, assessment.pk, self.trip.pk, self.observation.pk, filters
        )
        invalid_response = self.client.get(invalid_origin)
        self.assertContains(invalid_response, "Back to Processing")
        self.assertRedirects(
            self.client.post(invalid_response.context["review_url"]), assessment_url
        )

    def test_candidate_shows_only_its_current_comparison_before_and_after_selection(
        self,
    ):
        candidates = [
            {
                "latitude": 43.65,
                "longitude": -79.39,
                "address": "Synthetic candidate one",
            },
            {
                "latitude": 43.66,
                "longitude": -79.39,
                "address": "Synthetic candidate two",
            },
        ]
        assessment = self.assess(
            register_revision="candidate-check", candidates=candidates
        )
        assessment.reason = "register_position_conflict"
        assessment.details.update(
            candidate_finding_index=0,
            register_distance_m=171.8,
            original_postal_code="M5J 0A1",
            candidate_postal_code="M5J 0A2",
        )
        assessment.save(update_fields=("details", "reason"))
        comparison_url = self.address_url("trip_address_review", assessment)
        run = assessment.lookup.run
        candidate = finding_url(self.case.pk, run.pk, 0)
        self.client.force_login(self.owner)
        response = self.client.get(candidate)
        self.assertContains(response, "Use this estimate")
        self.assertContains(
            response, "The register and geocoder disagree on the address point."
        )
        self.assertContains(response, "171.8 m")
        self.assertContains(response, comparison_url)
        self.assertNotContains(
            self.client.get(finding_url(self.case.pk, run.pk, 1)), "171.8 m"
        )
        select_url = reverse(
            "core:analysis:select_estimate", args=[self.case.pk, run.pk, 0]
        )
        selected = self.client.post(select_url, {"action": "use"}, follow=True)
        self.assertContains(selected, "Stop using this estimate")
        self.assertContains(selected, "171.8 m")
        self.assertContains(selected, comparison_url)
        trip = self.client.get(
            reverse("geo:trip_detail", args=[self.case.pk, self.address_trip.pk])
        )
        self.assertContains(trip, "Selected address estimate")
        self.assertContains(trip, comparison_url)
        assessment.refresh_from_db()
        self.assertEqual(assessment.outcome, "flagged")
        self.assertIsNone(assessment.reviewed_at)

        self.assess(register_revision="new-lookup")
        self.assertNotContains(self.client.get(candidate), "171.8 m")

    def test_long_reported_address_shows_unavailable_lookup_and_retains_original(self):
        observation = VehicleLocationEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            vehicle=self.vehicle,
            title="Synthetic long address",
            address="A" * 2_001,
        )
        source = VehicleTripInput(
            case=self.case,
            generation=self.generation,
            observation=observation,
            sha256=observation.sha256,
            ordinal=500,
            snapshot=_snapshot(observation),
        )
        (row,) = source_positions(self.case, [source])
        self.assertEqual(row["position_label"], "Address is unsupported for lookup")
        self.assertEqual(row["place"], observation.address)
        self.assertEqual(
            row["url"],
            reverse(
                "core:evidence:detail",
                args=[self.case.pk, "vehicle-location", observation.pk],
            ),
        )

    def test_older_revision_cannot_clear_new_review_and_failed_stays_separate(self):
        self.assessment.details.update(register_unit="3", register_reference="old")
        self.assessment.save(update_fields=("details",))
        current = self.assess(register_revision="new")
        self.client.force_login(self.owner)
        previous = self.client.get(self.detail)
        self.assertContains(previous, "This is a previous address check")
        self.assertContains(previous, "Civic address and unit 3")
        self.assertNotContains(previous, "Mark reviewed")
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

        self.client.force_login(self.owner)
        wrong_case = reverse(
            "geo:trip_address_review", args=[self.other.pk, self.assessment.pk]
        )
        self.assertEqual(self.client.get(wrong_case).status_code, 404)

        self.client.force_login(self.editor)
        self.assertEqual(self.client.get(self.mark).status_code, 405)
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.editor)
        self.assertEqual(csrf_client.post(self.mark).status_code, 403)
        CaseMembership.objects.filter(case=self.case, user=self.editor).delete()
        self.assertEqual(self.client.post(self.mark).status_code, 404)
        self.assertEqual(self.client.get(self.detail).status_code, 404)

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
