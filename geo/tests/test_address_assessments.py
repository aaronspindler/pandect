"""A retained private lookup can map a trip without making a manual selection."""

from datetime import timedelta
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

from django.apps import apps
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from cases.models import CaseMembership
from core.analysis.services import start_run
from core.analysis.worker import process_run
from core.models import AnalysisRun
from core.task_delivery import TaskDelivery
from geo.address_assessments import (
    RETRY_DEADLINE,
    _assess,
    _retry,
    assess_lookup,
    assessments_for_observations,
    current_address_assessments,
    expire_retry,
)
from geo.address_register import RegisterResult
from geo.analysis.external.geocoding import Geocoder
from geo.models import TripAddressAssessment, VehicleLocationEvidence
from geo.tasks import assess_trip_address_lookup
from geo.tests.testing import LOCAL_GEOCODER, MapCaseFixtures
from geo.trip_jobs import prepare_addresses, process_trips
from geo.trip_models import VehicleTripGeneration, VehicleTripInput
from geo.trip_processing import prepare_case_trips, saved_trips

ADDRESS = "10 Example Street, Example City, ON, CAN, K1A 0A1"
RETRY = "10 Example Street, Example City, ON, CAN, K1A 0A2"


def candidate(postal="K1A 0A1"):
    return {
        "latitude": 43.65,
        "longitude": -79.39,
        "address": f"Synthetic returned display address {postal}",
        "granularity": "house",
        "reference_id": "node:1",
        "licence": "Synthetic provider licence",
        "address_components": {
            "house_number": "10",
            "road": "Example Street",
            "city": "Example City",
            "state": "Ontario",
            "country_code": "ca",
            "postcode": postal,
        },
    }


def building_reference(postal="K1A 0A1", *, revision="building-revision"):
    return RegisterResult(
        "matched",
        release="2026-06-26",
        reference="synthetic-address",
        location_reference="synthetic-building",
        latitude=43.6502,
        longitude=-79.39,
        postal_code=postal,
        attribution="Synthetic register attribution",
        revision=revision,
    )


class RegisterPointAssessmentTests(SimpleTestCase):
    def test_register_point_resolves_different_failed_or_uncertain_lookups(self):
        wrong_address = candidate()
        wrong_address["address_components"]["house_number"] = "12"
        close = candidate("K1A 0A2") | {"finding_index": 7}
        far = candidate() | {"latitude": 43.66, "finding_index": 8}
        with patch(
            "geo.address_assessments.lookup_address", return_value=building_reference()
        ):
            for results, kwargs in (
                ([], {"no_match": True}),
                ([], {"failure": "geocoder_unavailable"}),
                ([wrong_address], {}),
                ([close | {"granularity": "place"}], {}),
                ([close], {}),
                ([far, close], {}),
            ):
                with self.subTest(results=results, kwargs=kwargs):
                    outcome, reason, point, attribution, details = _assess(
                        ADDRESS, results, register_version="building-revision", **kwargs
                    )
                    self.assertEqual((outcome, reason), ("clear", "register_position"))
                    self.assertEqual(point, [43.6502, -79.39])
                    self.assertEqual(attribution, "Synthetic register attribution")
                    self.assertEqual(
                        details["register_location_reference"], "synthetic-building"
                    )
                    self.assertNotIn("retry_query", details)
                    if close in results:
                        self.assertEqual(details["candidate_finding_index"], 7)
                        self.assertAlmostEqual(
                            details["register_distance_m"], 22.2, delta=0.1
                        )
                    if "failure" in kwargs:
                        self.assertEqual(details["failure_code"], kwargs["failure"])

    def test_distant_precise_candidate_and_unconfirmed_postal_conflict_stay_flagged(
        self,
    ):
        for reference, results, expected_reason in (
            (
                building_reference(),
                [candidate("K1A 0A2") | {"latitude": 43.66}],
                "register_position_conflict",
            ),
            (
                building_reference(),
                [candidate("K1A 0A2; K1A 0A1") | {"latitude": 43.66}],
                "register_position_conflict",
            ),
            (building_reference("K1A 0A3"), [candidate("K1A 0A2")], "postal_disagrees"),
            (
                building_reference("K1A 0A2"),
                [candidate("K1A 0A2")],
                "register_position",
            ),
            (
                building_reference(""),
                [candidate("K1A 0A2")],
                "register_postal_unresolved",
            ),
        ):
            with (
                self.subTest(expected_reason=expected_reason),
                patch("geo.address_assessments.lookup_address", return_value=reference),
            ):
                outcome, reason, point, _, _ = _assess(
                    ADDRESS, results, register_version=reference.revision
                )
                self.assertEqual(reason, expected_reason)
                self.assertEqual(
                    outcome, "clear" if reason == "register_position" else "flagged"
                )
                self.assertEqual(point, [43.6502, -79.39])

    def test_comparison_links_the_candidate_that_decides_the_postal_outcome(self):
        close = candidate() | {"latitude": 43.6502, "finding_index": 2}
        different = candidate("K1A 0A2") | {"finding_index": 3}
        for postal, expected in (
            ("K1A 0A2", ("clear", "register_position")),
            ("", ("flagged", "register_postal_unresolved")),
        ):
            reference = building_reference(postal)
            with (
                self.subTest(postal=postal),
                patch("geo.address_assessments.lookup_address", return_value=reference),
            ):
                outcome, reason, _, _, details = _assess(
                    ADDRESS, [close, different], register_version=reference.revision
                )
                self.assertEqual((outcome, reason), expected)
                self.assertEqual(details["candidate_finding_index"], 3)
                self.assertEqual(details["candidate_postal_code"], "K1A 0A2")
                self.assertAlmostEqual(details["register_distance_m"], 22.2, delta=0.1)

    def test_missing_or_stale_reference_point_never_breaks_a_location_tie(self):
        for reference in (
            RegisterResult("ambiguous", revision="building-revision"),
            building_reference(revision="different-revision"),
        ):
            with (
                self.subTest(reference=reference),
                patch("geo.address_assessments.lookup_address", return_value=reference),
            ):
                outcome, reason, point, _, details = _assess(
                    ADDRESS,
                    [candidate(), candidate() | {"latitude": 43.66}],
                    register_version="building-revision",
                )
                self.assertEqual(
                    (outcome, reason, point), ("unmapped", "location_ambiguous", None)
                )
                self.assertNotIn("register_position", details)


@override_settings(**LOCAL_GEOCODER, PANDECT_ADDRESS_REGISTER_PATH="")
class TripAddressAssessmentTests(MapCaseFixtures, TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        start = timezone.now() - timedelta(days=2)
        originals = []
        for ordinal in range(3):
            item = VehicleLocationEvidence(
                case=cls.case,
                uploaded_by=cls.owner,
                vehicle=cls.vehicle,
                title=f"Synthetic trip input {ordinal}",
                address=ADDRESS
                if ordinal < 2
                else "11 Example Street, Example City, ON",
                observed_at=start + timedelta(minutes=ordinal),
                speed_kmh=10,
            )
            item._prepare_original()
            originals.append(item)
        VehicleLocationEvidence.objects.bulk_create(originals)
        cls.sources = originals[:2]
        cls.generation = prepare_case_trips(cls.owner, cls.case.pk)[0]
        for _ in range(5):
            if cls.generation.status != "queued":
                break
            process_trips(cls.generation.pk, cls.generation.token)
            cls.generation.refresh_from_db()
        if cls.generation.status != "complete" or not saved_trips(cls.case).exists():
            raise AssertionError("The trip assessment fixture has no completed trips.")

    def lookup(self, matches, *, actor=None):
        actor = actor or self.owner
        run, _ = start_run(
            actor,
            self.case.pk,
            "geocode_locations",
            [{"kind": "vehicle-location", "id": str(item.pk)} for item in self.sources],
            parameters={"reverse": False},
        )
        with patch.object(Geocoder, "lookup", return_value=matches) as lookup:
            process_run(str(run.pk))
        lookup.assert_called_once_with(address=ADDRESS)
        run.refresh_from_db()
        self.assertEqual(run.status, "complete", run.error_code)
        return run.result

    def test_new_lookup_enqueues_a_grouped_address_assessment(self):
        lookup = self.lookup([candidate()])
        self.assertTrue(
            TaskDelivery.objects.filter(
                task_path=assess_trip_address_lookup.module_path
            ).exists()
        )
        self.case.activity.refresh_from_db()
        work_revision = self.case.activity.work
        self.assertEqual(assess_lookup(lookup.pk, self.owner.pk), "complete")
        self.case.activity.refresh_from_db()
        self.assertGreater(self.case.activity.work, work_revision)
        assessment = current_address_assessments(self.case).get()
        self.assertEqual(
            (assessment.outcome, assessment.position), ("clear", [43.65, -79.39])
        )
        self.assertEqual(assessment.sources.count(), 2)
        self.assertFalse(lookup.reviews.exists())
        self.assertEqual(
            assessments_for_observations(
                self.case, [(item.pk, item.sha256) for item in self.sources]
            ),
            {item.pk: assessment for item in self.sources},
        )
        self.assertFalse(current_address_assessments(self.other).exists())

    def test_grouped_assessment_stays_current_for_any_matching_source(self):
        lookup = self.lookup([candidate()])
        assess_lookup(lookup.pk, self.owner.pk)
        assessment = current_address_assessments(self.case).get()
        first, second = lookup.run.inputs
        lookup_run = {
            "case": self.case,
            "requested_by": self.owner,
            "operation": lookup.run.operation,
            "method_version": lookup.run.method_version,
            "parameters": lookup.run.parameters,
        }
        AnalysisRun.objects.create(**lookup_run, inputs=[first])
        AnalysisRun.objects.create(
            **lookup_run,
            inputs=[second | {"sha256": "0" * 64}, second | {"kind": "location"}],
        )
        self.assertEqual(current_address_assessments(self.case).get(), assessment)

        AnalysisRun.objects.create(**lookup_run, inputs=[second], status="failed")
        self.assertFalse(current_address_assessments(self.case).exists())

    def test_assessment_batches_preflight_but_keeps_address_groups_separate(self):
        observations = list(
            VehicleLocationEvidence.objects.filter(case=self.case, vehicle=self.vehicle)
            .order_by("observed_at")
            .values_list("pk", flat=True)
        )
        run, _ = start_run(
            self.owner,
            self.case.pk,
            "geocode_locations",
            [{"kind": "vehicle-location", "id": str(pk)} for pk in observations],
            parameters={"reverse": False},
        )
        with patch.object(Geocoder, "lookup", return_value=[]):
            process_run(str(run.pk))
        lookup = run.result

        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(assess_lookup(lookup.pk, self.owner.pk), "complete")

        observation_reads = [
            query["sql"]
            for query in queries
            if query["sql"].startswith('SELECT "geo_vehiclelocationevidence"."id"')
        ]
        self.assertEqual(len(observation_reads), 3)
        self.assertEqual(
            sum(
                '"geo_vehiclelocationevidence"."address"' in sql
                for sql in observation_reads
            ),
            1,
        )
        self.assertCountEqual(
            [
                set(assessment.sources.values_list("observation_id", flat=True))
                for assessment in TripAddressAssessment.objects.filter(lookup=lookup)
            ],
            [set(observations[:2]), {observations[2]}],
        )

    def test_assessment_rechecks_for_lookup_superseded_during_preflight(self):
        lookup = self.lookup([candidate()])
        superseded, current = lookup.run.inputs

        def supersede_first_observation(*args, **kwargs):
            AnalysisRun.objects.create(
                case=self.case,
                requested_by=self.owner,
                operation=lookup.run.operation,
                method_version=lookup.run.method_version,
                parameters=lookup.run.parameters,
                inputs=[superseded],
                status="failed",
            )
            return _assess(*args, **kwargs)

        with patch(
            "geo.address_assessments._assess", side_effect=supersede_first_observation
        ):
            self.assertEqual(assess_lookup(lookup.pk, self.owner.pk), "complete")

        assessment = TripAddressAssessment.objects.get(lookup=lookup)
        self.assertEqual(
            str(assessment.sources.get().observation_id), current["evidence_id"]
        )

    def test_current_lookup_breaks_equal_creation_times_by_run_id(self):
        lookup = self.lookup([candidate()])
        assess_lookup(lookup.pk, self.owner.pk)
        assessment = current_address_assessments(self.case).get()
        for run_id, expected in (
            (UUID("ffffffff-ffff-ffff-ffff-ffffffffffff"), assessment),
            (UUID(int=0), None),
        ):
            run = AnalysisRun.objects.create(
                pk=run_id,
                case=self.case,
                requested_by=self.owner,
                operation=lookup.run.operation,
                method_version=lookup.run.method_version,
                parameters=lookup.run.parameters,
                inputs=lookup.run.inputs,
            )
            AnalysisRun.objects.filter(pk=run.pk).update(
                created_at=lookup.run.created_at
            )
            self.assertEqual(current_address_assessments(self.case).first(), expected)

    def test_completed_empty_lookup_retries_once_and_keeps_the_response_private(self):
        lookup = self.lookup([])
        reference = RegisterResult(
            "matched",
            release="2026-06-26",
            reference="example-record",
            postal_code="K1A 0A2",
            query=RETRY,
            attribution="Synthetic register attribution",
        )
        with (
            patch("geo.address_assessments.lookup_address", return_value=reference),
            patch.object(
                Geocoder, "lookup", return_value=[candidate("K1A 0A2")]
            ) as outbound,
        ):
            assess_lookup(lookup.pk, self.owner.pk)
            assess_lookup(lookup.pk, self.editor.pk)
        outbound.assert_called_once_with(address=RETRY)
        assessment = current_address_assessments(self.case).get()
        self.assertEqual(assessment.outcome, "clear")
        self.assertEqual(assessment.details["register_release"], "2026-06-26")
        self.assertEqual(assessment.details["retry_postal_code"], "K1A 0A2")
        self.assertNotIn(RETRY, str(lookup.data))
        self.assertNotIn("example-record", str(lookup.data))
        self.assertEqual(lookup.data["items"][0]["label"], "No geocode match")

    def test_reference_disagreement_remains_flagged(self):
        lookup = self.lookup([candidate("K1A 0A2")])
        with patch(
            "geo.address_assessments.lookup_address",
            return_value=RegisterResult("matched", postal_code="K1A 0A3"),
        ):
            assess_lookup(lookup.pk, self.owner.pk)
        assessment = current_address_assessments(self.case).get()
        self.assertEqual(assessment.outcome, "flagged")
        self.assertEqual(assessment.reason, "postal_disagrees")
        self.assertEqual(assessment.position, [43.65, -79.39])

    def test_register_agrees_only_with_original_and_does_not_connect_estimate(self):
        lookup = self.lookup([candidate("K1A 0A2")])
        with patch(
            "geo.address_assessments.lookup_address",
            return_value=RegisterResult("matched", postal_code="K1A 0A1"),
        ):
            assess_lookup(lookup.pk, self.owner.pk)
        assessment = current_address_assessments(self.case).get()
        self.assertEqual(
            (assessment.outcome, assessment.reason), ("flagged", "postal_disagrees")
        )
        self.assertEqual(assessment.details["original_postal_code"], "K1A 0A1")
        self.assertEqual(assessment.details["candidate_postal_code"], "K1A 0A2")
        self.assertEqual(assessment.details["register_postal_code"], "K1A 0A1")
        self.client.force_login(self.viewer)
        trip = saved_trips(self.case).get()
        url = reverse("geo:trip_detail", args=(self.case.pk, trip.pk))
        position = self.client.get(
            url, {"cursor": 0}, HTTP_ACCEPT="application/json"
        ).json()["positions"][0]
        self.assertEqual(position["flag_position"], [43.65, -79.39])
        self.assertIsNone(position["position"])
        self.assertFalse(position["connect"])

    def test_migration_retains_and_supersedes_a_legacy_clear_conflict(self):
        lookup = self.lookup([candidate("K1A 0A2")])
        with patch(
            "geo.address_assessments.lookup_address",
            return_value=RegisterResult("matched", postal_code="K1A 0A1"),
        ):
            assess_lookup(lookup.pk, self.owner.pk)
        previous = current_address_assessments(self.case).get()
        TripAddressAssessment.objects.filter(pk=previous.pk).update(
            method_version="trip-address.1", outcome="clear", reason="postal_checked"
        )
        correction = import_module("geo.migrations.0010_review_postal_conflicts")
        correction.review_postal_conflicts(apps, SimpleNamespace(connection=connection))
        previous.refresh_from_db()
        self.assertEqual(
            (previous.outcome, previous.reason), ("clear", "postal_checked")
        )
        current = current_address_assessments(self.case).get()
        self.assertNotEqual(current.pk, previous.pk)
        self.assertEqual(
            (current.outcome, current.reason), ("flagged", "postal_disagrees")
        )
        self.assertEqual(current.details, previous.details)
        self.assertEqual(current.sources.count(), previous.sources.count())

    def test_imprecise_civic_match_is_flagged_after_postal_corroboration(self):
        match = candidate("K1A 0A2") | {"granularity": "place"}
        lookup = self.lookup([match])
        with patch(
            "geo.address_assessments.lookup_address",
            return_value=RegisterResult("matched", postal_code="K1A 0A2"),
        ) as register:
            assess_lookup(lookup.pk, self.owner.pk)
        register.assert_called_once()
        assessment = current_address_assessments(self.case).get()
        self.assertEqual(assessment.outcome, "flagged")
        self.assertEqual(assessment.reason, "location_uncertain")
        self.assertEqual(assessment.details["register_postal_code"], "K1A 0A2")

    def test_register_change_keeps_one_retry_for_the_original_lookup(self):
        lookup = self.lookup([])
        with (
            patch(
                "geo.address_assessments.address_register_revision",
                return_value="revision-a",
            ) as revision,
            patch(
                "geo.address_assessments.lookup_address",
                return_value=RegisterResult(
                    "matched", postal_code="K1A 0A2", query=RETRY, revision="revision-a"
                ),
            ) as register,
            patch.object(
                Geocoder, "lookup", return_value=[candidate("K1A 0A2")]
            ) as outbound,
        ):
            assess_lookup(lookup.pk, self.owner.pk)
            previous = current_address_assessments(self.case).get()
            revision.return_value = "revision-b"
            register.return_value = RegisterResult(
                "matched", postal_code="K1A 0A2", query=RETRY, revision="revision-b"
            )
            assess_lookup(lookup.pk, self.owner.pk)
            reassessed = current_address_assessments(self.case).get()
            self.assertEqual(reassessed.outcome, "clear")
            self.assertEqual(reassessed.details["retry_reused_from"], str(previous.pk))
            revision.return_value = "revision-c"
            register.return_value = RegisterResult(
                "matched",
                postal_code="K1A 0A3",
                query=RETRY.replace("0A2", "0A3"),
                revision="revision-c",
            )
            assess_lookup(lookup.pk, self.owner.pk)
        outbound.assert_called_once_with(address=RETRY)
        current = current_address_assessments(self.case).get()
        self.assertNotEqual(current.pk, previous.pk)
        self.assertEqual(current.reason, "retry_already_used")

    def test_register_replacement_during_lookup_does_not_use_the_different_release(
        self,
    ):
        lookup = self.lookup([])
        with (
            patch(
                "geo.address_assessments.address_register_revision",
                return_value="revision-a",
            ),
            patch(
                "geo.address_assessments.lookup_address",
                return_value=RegisterResult(
                    "matched",
                    postal_code="K1A 0A2",
                    query=RETRY,
                    revision="revision-b",
                ),
            ),
            patch.object(Geocoder, "lookup") as outbound,
        ):
            assess_lookup(lookup.pk, self.owner.pk)
        outbound.assert_not_called()
        assessment = current_address_assessments(self.case).get()
        self.assertEqual(assessment.reason, "register_unavailable")
        self.assertNotIn("register_release", assessment.details)

    def test_switching_back_to_a_register_reuses_its_check_and_invalidates_geometry(
        self,
    ):
        lookup = self.lookup([candidate("K1A 0A2")])
        self.client.force_login(self.viewer)
        trip = saved_trips(self.case).get()
        url = reverse("geo:trip_detail", args=(self.case.pk, trip.pk))
        with (
            patch(
                "geo.address_assessments.address_register_revision",
                return_value="revision-a",
            ) as revision,
            patch(
                "geo.address_assessments.lookup_address",
                return_value=RegisterResult(
                    "matched", postal_code="K1A 0A2", revision="revision-a"
                ),
            ) as register,
        ):
            assess_lookup(lookup.pk, self.owner.pk)
            first = current_address_assessments(self.case).get(outcome="clear")
            revision.return_value = "revision-b"
            register.return_value = RegisterResult(
                "matched", postal_code="K1A 0A1", revision="revision-b"
            )
            assess_lookup(lookup.pk, self.owner.pk)
            second = current_address_assessments(self.case).get(outcome="flagged")
            old_geometry = self.client.get(
                url, {"cursor": 0}, HTTP_ACCEPT="application/json"
            ).json()
            self.assertEqual(old_geometry["positions"][0]["kind"], "flagged")

            revision.return_value = "revision-a"
            self.assertEqual(current_address_assessments(self.case).get(), first)
            self.assertEqual(
                self.client.get(
                    url,
                    {"cursor": 0, "revision": old_geometry["revision"]},
                    HTTP_ACCEPT="application/json",
                ).status_code,
                409,
            )
            geometry = self.client.get(
                url, {"cursor": 0}, HTTP_ACCEPT="application/json"
            ).json()
            self.assertEqual(geometry["positions"][0]["kind"], "estimate")
        second.refresh_from_db()
        self.assertEqual(second.outcome, "flagged")
        self.assertEqual(TripAddressAssessment.objects.filter(lookup=lookup).count(), 2)

    def test_old_register_result_cannot_supersede_a_later_release(self):
        lookup = self.lookup([candidate("K1A 0A2")])

        def replace_register(_address):
            revision.return_value = "revision-b"
            with patch(
                "geo.address_assessments.lookup_address",
                return_value=RegisterResult(
                    "matched", postal_code="K1A 0A1", revision="revision-b"
                ),
            ):
                self.assertEqual(assess_lookup(lookup.pk, self.editor.pk), "complete")
            return RegisterResult(
                "matched", postal_code="K1A 0A3", revision="revision-a"
            )

        with (
            patch(
                "geo.address_assessments.address_register_revision",
                return_value="revision-a",
            ) as revision,
            patch(
                "geo.address_assessments.lookup_address", side_effect=replace_register
            ),
        ):
            self.assertEqual(assess_lookup(lookup.pk, self.owner.pk), "complete")
        assessment = current_address_assessments(self.case).get()
        self.assertEqual(
            (assessment.register_revision, assessment.outcome),
            ("revision-b", "flagged"),
        )
        self.assertEqual(TripAddressAssessment.objects.filter(lookup=lookup).count(), 1)

    def test_expired_reservation_cannot_dispatch_the_corrected_address(self):
        lookup = self.lookup([])
        with (
            patch(
                "geo.address_assessments.lookup_address",
                return_value=RegisterResult(
                    "matched", postal_code="K1A 0A2", query=RETRY
                ),
            ),
            patch("geo.address_assessments._retry"),
        ):
            self.assertEqual(assess_lookup(lookup.pk, self.owner.pk), "complete")
        assessment = current_address_assessments(self.case).get(outcome="queued")
        TripAddressAssessment.objects.filter(pk=assessment.pk).update(
            retry_attempted_at=timezone.now() - RETRY_DEADLINE,
        )
        with patch.object(Geocoder, "lookup") as outbound:
            _retry(assessment, self.owner.pk)
        outbound.assert_not_called()
        assessment.refresh_from_db()
        self.assertEqual(
            (assessment.outcome, assessment.reason), ("failed", "retry_interrupted")
        )

    def test_replacement_during_retry_does_not_publish_the_old_response(self):
        lookup = self.lookup([])

        def replace_register(*, address):
            self.assertEqual(address, RETRY)
            revision.return_value = "revision-b"
            return [candidate("K1A 0A2")]

        with (
            patch(
                "geo.address_assessments.address_register_revision",
                return_value="revision-a",
            ) as revision,
            patch(
                "geo.address_assessments.lookup_address",
                return_value=RegisterResult(
                    "matched",
                    postal_code="K1A 0A2",
                    query=RETRY,
                    revision="revision-a",
                ),
            ),
            patch.object(Geocoder, "lookup", side_effect=replace_register) as outbound,
        ):
            self.assertEqual(assess_lookup(lookup.pk, self.owner.pk), "complete")
        outbound.assert_called_once_with(address=RETRY)
        assessment = current_address_assessments(self.case).get()
        self.assertEqual(
            (assessment.outcome, assessment.reason), ("failed", "access_changed")
        )
        self.assertIsNone(assessment.position)

    def test_membership_into_another_generation_does_not_assess_the_original(self):
        lookup = self.lookup([candidate()])
        prior = VehicleTripGeneration.objects.create(
            case=self.case,
            vehicle=self.vehicle,
            state=self.generation.state,
            revision=self.generation.revision,
            method_version=self.generation.method_version,
            requested_by=self.owner,
            status="superseded",
        )
        active_input = self.generation.inputs.get(observation=self.sources[0])
        superseded_input = VehicleTripInput.objects.create(
            case=self.case,
            generation=prior,
            observation=active_input.observation,
            ordinal=active_input.ordinal,
            sha256=active_input.sha256,
            snapshot=active_input.snapshot,
        )
        active_input.memberships.update(input=superseded_input)
        self.assertEqual(assess_lookup(lookup.pk, self.owner.pk), "complete")
        assessment = current_address_assessments(self.case).get()
        self.assertEqual(assessment.sources.get().observation, self.sources[1])

    def test_interrupted_attempt_is_recoverable_without_automatic_replay(self):
        lookup = self.lookup([])
        with (
            patch(
                "geo.address_assessments.lookup_address",
                return_value=RegisterResult(
                    "matched", postal_code="K1A 0A2", query=RETRY
                ),
            ),
            patch.object(Geocoder, "lookup", side_effect=KeyboardInterrupt) as outbound,
        ):
            with self.assertRaises(KeyboardInterrupt):
                assess_lookup(lookup.pk, self.owner.pk)
            assessment = current_address_assessments(self.case).get(outcome="queued")
            TripAddressAssessment.objects.filter(pk=assessment.pk).update(
                retry_attempted_at=timezone.now() - RETRY_DEADLINE,
            )
            expire_retry(assessment.pk)
            assess_lookup(lookup.pk, self.owner.pk)
        outbound.assert_called_once()
        assessment.refresh_from_db()
        self.assertEqual(
            (assessment.outcome, assessment.reason), ("failed", "retry_interrupted")
        )

    def test_existing_completed_trip_prepares_assessments_from_retained_lookups(self):
        lookup = self.lookup([candidate()])
        TaskDelivery.objects.filter(
            task_path=assess_trip_address_lookup.module_path
        ).delete()
        type(self.generation).objects.filter(pk=self.generation.pk).update(
            geocode_status="complete",
            geocode_assessment_revision="",
        )
        updated = prepare_case_trips(self.owner, self.case.pk)[0]
        self.assertEqual(updated.pk, self.generation.pk)
        self.assertEqual(updated.geocode_status, "queued")
        self.assertEqual(prepare_addresses(updated.pk, updated.token), "complete")
        self.assertTrue(
            TaskDelivery.objects.filter(
                task_path=assess_trip_address_lookup.module_path
            ).exists()
        )
        self.assertEqual(assess_lookup(lookup.pk, self.owner.pk), "complete")
        self.assertEqual(current_address_assessments(self.case).get().outcome, "clear")

    def test_case_trip_preparation_rechecks_existing_postal_conflicts(self):
        lookup = self.lookup([candidate("K1A 0A2")])
        prior_reference = RegisterResult(
            "matched", postal_code="K1A 0A1", revision="postal-only"
        )
        with (
            patch(
                "geo.address_assessments.address_register_revision",
                return_value="postal-only",
            ) as revision,
            patch(
                "geo.address_assessments.lookup_address", return_value=prior_reference
            ) as register,
        ):
            assess_lookup(lookup.pk, self.owner.pk)
            old = current_address_assessments(self.case).get(outcome="flagged")
            old.reviewed_at = timezone.now()
            old.reviewed_by = self.owner
            old.save(update_fields=("reviewed_at", "reviewed_by"))
            TaskDelivery.objects.filter(
                task_path=assess_trip_address_lookup.module_path
            ).delete()
            VehicleTripGeneration.objects.filter(pk=self.generation.pk).update(
                geocode_status="complete",
                geocode_assessment_revision=f"{old.method_version}:postal-only",
            )

            revision.return_value = "building-revision"
            register.return_value = building_reference()
            self.client.force_login(self.owner)
            self.assertContains(
                self.client.get(reverse("geo:case_map", args=(self.case.pk,))),
                "Prepare trips",
            )
            self.assertEqual(
                self.client.post(
                    reverse("geo:prepare_trips", args=(self.case.pk,))
                ).status_code,
                302,
            )
            self.generation.refresh_from_db()
            self.assertEqual(self.generation.geocode_status, "queued")
            with patch.object(Geocoder, "lookup") as outbound:
                self.assertEqual(
                    prepare_addresses(self.generation.pk, self.generation.token),
                    "complete",
                )
                self.assertTrue(
                    TaskDelivery.objects.filter(
                        task_path=assess_trip_address_lookup.module_path,
                        args_kwargs__args=[str(lookup.pk), str(self.owner.pk)],
                    ).exists()
                )
                self.assertEqual(assess_lookup(lookup.pk, self.owner.pk), "complete")
            outbound.assert_not_called()
            current = current_address_assessments(self.case).get()
            self.assertEqual(
                (current.outcome, current.reason), ("clear", "register_position")
            )
            self.assertEqual(current.sources.count(), 2)
            self.assertEqual(current.details["candidate_postal_code"], "K1A 0A2")
            old.refresh_from_db()
            self.assertEqual(old.outcome, "flagged")
            self.assertEqual(old.reviewed_by, self.owner)
            self.assertNotEqual(current.pk, old.pk)

            trip = saved_trips(self.case).get()
            self.client.force_login(self.viewer)
            position = self.client.get(
                reverse("geo:trip_detail", args=(self.case.pk, trip.pk)),
                {"cursor": 0},
                HTTP_ACCEPT="application/json",
            ).json()["positions"][0]
            self.assertEqual(position["position"], [43.6502, -79.39])
            self.assertTrue(position["connect"])

    def test_owner_can_recheck_retained_lookup_after_editor_loses_access(self):
        lookup = self.lookup([candidate()], actor=self.editor)
        VehicleTripGeneration.objects.filter(pk=self.generation.pk).update(
            geocode_status="complete", geocode_assessment_revision=""
        )
        generation = prepare_case_trips(self.editor, self.case.pk)[0]
        self.assertEqual(generation.geocode_requested_by, self.editor)
        self.assertEqual(prepare_addresses(generation.pk, generation.token), "complete")
        CaseMembership.objects.filter(case=self.case, user=self.editor).delete()
        self.assertEqual(assess_lookup(lookup.pk, self.editor.pk), "unavailable")
        self.assertFalse(current_address_assessments(self.case).exists())

        trip = saved_trips(self.case).get()
        url = reverse("geo:trip_detail", args=(self.case.pk, trip.pk))
        prepare = reverse(
            "geo:prepare_trips", args=(self.case.pk,), query={"from_trip": trip.pk}
        )
        form = {"vehicle_id": self.vehicle.pk, "recheck_generation": generation.pk}
        self.client.force_login(self.viewer)
        self.assertNotContains(self.client.get(url), "Check saved addresses again")
        self.assertEqual(self.client.post(prepare, form).status_code, 403)

        self.client.force_login(self.owner)
        self.assertContains(self.client.get(url), "Check saved addresses again")
        self.assertRedirects(self.client.post(prepare, form), url + "#trip-list")
        generation.refresh_from_db()
        self.assertEqual(generation.geocode_status, "queued")
        token = generation.token
        self.assertRedirects(self.client.post(prepare, form), url + "#trip-list")
        generation.refresh_from_db()
        self.assertEqual(generation.token, token)

        with patch.object(Geocoder, "lookup") as outbound:
            self.assertEqual(prepare_addresses(generation.pk, token), "complete")
            self.assertTrue(
                TaskDelivery.objects.filter(
                    task_path=assess_trip_address_lookup.module_path,
                    args_kwargs__args=[str(lookup.pk), str(self.owner.pk)],
                ).exists()
            )
            self.assertEqual(assess_lookup(lookup.pk, self.owner.pk), "complete")
        outbound.assert_not_called()
        self.assertEqual(current_address_assessments(self.case).get().lookup, lookup)
        self.assertNotContains(self.client.get(url), "Check saved addresses again")

    def test_old_formatted_result_refreshes_once_using_the_original_address(self):
        legacy_candidate = candidate() | {
            "address": (
                "10, Example Street, Example Neighbourhood, Example City, "
                "Ontario, K1A 0A1, Canada"
            ),
        }
        legacy_candidate.pop("address_components")
        lookup = self.lookup([legacy_candidate])
        type(self.generation).objects.filter(pk=self.generation.pk).update(
            geocode_status="complete",
            geocode_assessment_revision="",
        )
        updated = prepare_case_trips(self.owner, self.case.pk)[0]
        self.assertEqual(prepare_addresses(updated.pk, updated.token), "complete")
        newer = type(lookup.run).objects.filter(
            case=self.case, operation="geocode_locations", status="queued"
        )
        matching = next(
            run
            for run in newer
            if any(
                str(self.sources[0].pk) == source["evidence_id"]
                for source in run.inputs
            )
        )
        with patch.object(Geocoder, "lookup", return_value=[candidate()]) as outbound:
            process_run(matching.pk)
        outbound.assert_any_call(address=ADDRESS)
        matching.refresh_from_db()
        self.assertEqual(assess_lookup(matching.result.pk, self.owner.pk), "complete")
        assessment = current_address_assessments(self.case).get(
            sources__observation=self.sources[0]
        )
        self.assertEqual(assessment.lookup_id, matching.result.pk)
        self.assertEqual(assessment.outcome, "clear")
        self.assertEqual(
            prepare_case_trips(self.owner, self.case.pk)[0].geocode_status, "complete"
        )

    def test_revoked_editor_cannot_assess_or_send_corrected_address(self):
        lookup = self.lookup([], actor=self.editor)
        CaseMembership.objects.filter(case=self.case, user=self.editor).delete()
        with patch.object(Geocoder, "lookup") as outbound:
            self.assertEqual(assess_lookup(lookup.pk, self.editor.pk), "unavailable")
        outbound.assert_not_called()
        self.assertFalse(TripAddressAssessment.objects.filter(lookup=lookup).exists())
