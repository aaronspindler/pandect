"""Trip paths distinguish reported, selected, automatic and flagged positions."""

from html import escape
from unittest.mock import patch

from django.test import Client, TestCase, override_settings
from django.urls import reverse

from cases.models import CaseMembership
from core.analysis.navigation import finding_url
from core.analysis.services import start_run
from core.analysis.worker import process_run
from core.evidence.citation_navigation import citation_link
from core.models import AnalysisReview, AnalysisRun
from geo.address_assessments import METHOD_VERSION as ADDRESS_METHOD_VERSION
from geo.address_review_views import trip_address_review_url
from geo.analysis.external.geocoding import Geocoder
from geo.assessment_models import TripAddressAssessment, TripAddressAssessmentSource
from geo.tests.test_map import SavedTripFixtures
from geo.tests.testing import LOCAL_GEOCODER
from geo.trip_geometry import geometry_revision, source_positions
from geo.trip_processing import trip_sources


@override_settings(**LOCAL_GEOCODER)
class ReviewedTripGeometryTests(SavedTripFixtures, TestCase):
    def setUp(self):
        self.address_trip, self.addresses = self.add_trip(addresses=True, minute=60)
        self.address_url = reverse(
            "geo:trip_detail", args=(self.case.pk, self.address_trip.pk)
        )
        self.client.force_login(self.viewer)

    def lookup(self, candidates=None, *, complete=True, source=None):
        run, _ = start_run(
            self.owner,
            self.case.pk,
            "geocode_locations",
            [
                {
                    "kind": "vehicle-location",
                    "id": str((source or self.addresses[0]).pk),
                }
            ],
            parameters={"reverse": False},
        )
        if complete:
            with patch.object(
                Geocoder,
                "lookup",
                return_value=candidates
                or [
                    {
                        "latitude": 43.65,
                        "longitude": -79.39,
                        "address": "Synthetic resolved road",
                        "granularity": "street",
                        "reference_id": "way:1",
                        "licence": "Synthetic licence",
                    }
                ],
            ):
                process_run(str(run.pk))
            run.refresh_from_db()
            self.assertEqual(run.status, "complete")
        return run

    def review(self, run, index=0, decision="accepted"):
        return AnalysisReview.objects.create(
            case=self.case,
            result=run.result,
            reviewed_by=self.owner,
            item_index=index,
            decision=decision,
        )

    def assessment(self, run, source, *, outcome, reason, position):
        assessment = TripAddressAssessment.objects.create(
            case=self.case,
            lookup=run.result,
            finding_index=0,
            method_version=ADDRESS_METHOD_VERSION,
            outcome=outcome,
            reason=reason,
            position=position,
            attribution="Synthetic licence",
        )
        TripAddressAssessmentSource.objects.create(
            case=self.case,
            assessment=assessment,
            observation=source,
            sha256=source.sha256,
        )
        return assessment

    def positions(self):
        return self.client.get(self.address_url, HTTP_ACCEPT="application/json").json()

    def test_direct_saved_trip_offers_scoped_address_preparation(self):
        self.assertNotContains(self.client.get(self.address_url), "data-auto-prepare")
        self.client.force_login(self.owner)
        self.assertNotContains(
            self.client.get(self.detail_url, {"view": "estimates"}), "data-auto-prepare"
        )

        page = self.client.get(self.address_url, {"view": "estimates"})
        self.assertContains(page, "data-auto-prepare")
        self.assertContains(page, f'name="vehicle_id" value="{self.vehicle.pk}"')
        prepare = reverse(
            "geo:prepare_trips",
            args=(self.case.pk,),
            query={"view": "estimates", "from_trip": self.address_trip.pk},
        )
        self.assertContains(page, prepare.replace("&", "&amp;"))
        self.generation.refresh_from_db()
        self.assertEqual(self.generation.geocode_status, "complete")
        self.assertRedirects(
            self.client.post(prepare, {"vehicle_id": self.vehicle.pk}),
            self.address_url + "?view=estimates",
        )
        self.generation.refresh_from_db()
        self.assertEqual(self.generation.geocode_status, "queued")
        self.assertNotContains(self.client.get(self.address_url), "data-auto-prepare")

    def test_estimate_selection_returns_to_the_same_cited_finding(self):
        run = self.lookup()
        self.client.force_login(self.editor)
        reader = finding_url(self.case.pk, run.pk, 0)
        origin = reverse("geo:case_map", args=[self.case.pk])
        link = citation_link(reader, origin, self.case.pk, "Back to trips")
        page = self.client.get(link)
        url = reverse(
            "core:analysis:select_estimate",
            args=[self.case.pk, run.pk, 0],
            query=page.context["review_query"],
        )
        self.assertContains(page, f'action="{escape(url)}"')
        self.assertRedirects(self.client.post(url, {"action": "use"}), link)
        self.assertContains(self.client.get(link), "Back to trips")
        self.assertRedirects(self.client.post(url + "x", {"action": "stop"}), reader)

        other = self.lookup(source=self.addresses[1])
        other_action = reverse(
            "core:analysis:select_estimate",
            args=[self.case.pk, other.pk, 0],
            query=page.context["review_query"],
        )
        self.assertRedirects(
            self.client.post(other_action, {"action": "use"}),
            finding_url(self.case.pk, other.pk, 0),
        )

    def test_estimate_action_requires_current_case_edit_access(self):
        run = self.lookup()
        url = reverse("core:analysis:select_estimate", args=[self.case.pk, run.pk, 0])
        detail = reverse("core:analysis:detail", args=[self.case.pk, run.pk])
        self.assertNotContains(self.client.get(detail), "Use this estimate")
        self.assertEqual(self.client.post(url, {"action": "use"}).status_code, 403)
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.post(url, {"action": "use"}).status_code, 404)
        self.client.force_login(self.editor)
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.editor)
        self.assertEqual(csrf_client.post(url, {"action": "use"}).status_code, 403)
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.client.post(url, {"action": "invalid"}).status_code, 400)
        invalid_index = reverse(
            "core:analysis:select_estimate", args=[self.case.pk, run.pk, 1]
        )
        self.assertEqual(
            self.client.post(invalid_index, {"action": "use"}).status_code, 404
        )
        for _ in range(2):
            self.assertRedirects(
                self.client.post(url, {"action": "use"}),
                detail + "?page=1&finding=1#finding-1",
            )
        self.assertEqual(run.result.reviews.count(), 1)
        self.assertContains(self.client.get(detail), "Stop using this estimate")
        CaseMembership.objects.filter(case=self.case, user=self.editor).delete()
        self.assertEqual(self.client.post(url, {"action": "stop"}).status_code, 404)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(url, {"action": "stop"}).status_code, 302)
        self.assertTrue(
            all(row["position"] is None for row in self.positions()["positions"])
        )

    def test_unassessed_legacy_address_retains_manual_selection(
        self,
    ):
        original = (
            self.addresses[0].address,
            self.addresses[0].latitude,
            self.addresses[0].sha256,
        )
        run = self.lookup()
        data = self.positions()
        self.assertEqual(len(data["positions"]), 3)
        self.assertFalse(data["can_reuse"])
        self.assertTrue(all(row["position"] is None for row in data["positions"]))
        detail = self.client.get(self.address_url)
        self.assertContains(detail, "Open address lookup")
        self.assertContains(detail, self.addresses[0].address)
        self.assertContains(detail, "Show address-only observations")
        self.assertNotContains(detail, "Review address estimates for this trip")
        estimates = self.client.get(self.address_url, {"view": "estimates"})
        self.assertContains(estimates, "Show all trip observations")
        self.assertContains(estimates, "Open address lookup")
        self.assertEqual(estimates.context["source_page"].paginator.count, 3)
        self.review(run)
        accepted = self.positions()
        self.assertFalse(accepted["can_reuse"])
        self.assertEqual(accepted["positions"][0]["position"], [43.65, -79.39])
        self.assertIsNone(accepted["positions"][1]["position"])
        self.assertEqual(accepted["positions"][0]["label"], "Selected address estimate")
        self.assertIn("Synthetic licence", accepted["positions"][0]["attribution"])
        self.assertNotEqual(data["revision"], accepted["revision"])
        self.addresses[0].refresh_from_db()
        self.assertEqual(
            (
                self.addresses[0].address,
                self.addresses[0].latitude,
                self.addresses[0].sha256,
            ),
            original,
        )
        self.review(run, decision="rejected")
        self.assertIsNone(self.positions()["positions"][0]["position"])
        self.assertEqual(
            self.client.get(
                self.address_url,
                {"revision": accepted["revision"]},
                HTTP_ACCEPT="application/json",
            ).status_code,
            409,
        )

    def test_address_geometry_refreshes_after_older_lookup_result_is_removed(self):
        older = self.lookup()
        self.review(older)
        # A later unrelated lookup and review keep the case-wide revision stable.
        newer = self.lookup(source=self.addresses[1])
        self.review(newer)
        before = self.positions()
        self.assertIsNotNone(before["positions"][0]["position"])
        self.assertFalse(before["can_reuse"])

        older.result.delete()
        current = self.positions()
        self.assertEqual(before["revision"], current["revision"])
        self.assertIsNone(current["positions"][0]["position"])
        self.assertIsNotNone(current["positions"][1]["position"])
        self.assertEqual(
            self.client.get(
                self.address_url,
                {"revision": before["revision"], "recheck": "1"},
                HTTP_ACCEPT="application/json",
            ).status_code,
            409,
        )

    def test_reported_cache_survives_unrelated_lookup_and_review(self):
        before = self.client.get(self.detail_url, HTTP_ACCEPT="application/json").json()
        self.assertTrue(before["can_reuse"])
        self.review(self.lookup())
        response = self.client.get(
            self.detail_url,
            {"revision": before["revision"], "recheck": "1"},
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(response.status_code, 204)
        after = self.client.get(self.detail_url, HTTP_ACCEPT="application/json").json()
        self.assertEqual(after["revision"], before["revision"])

    def test_ambiguous_multiple_accepted_estimates_do_not_choose_a_route(self):
        run = self.lookup(
            [
                {
                    "latitude": 43.65,
                    "longitude": -79.39,
                    "address": "Synthetic first",
                    "reference_id": "way:1",
                },
                {
                    "latitude": 43.66,
                    "longitude": -79.40,
                    "address": "Synthetic second",
                    "reference_id": "way:2",
                },
            ]
        )
        self.review(run, 0)
        self.review(run, 1)
        data = self.positions()
        self.assertIsNone(data["positions"][0]["position"])
        self.assertIn("Multiple estimates selected", data["positions"][0]["label"])
        self.review(run, 0, "rejected")
        self.assertEqual(self.positions()["positions"][0]["position"], [43.66, -79.4])

    def test_older_review_survives_pending_lookup_but_requires_private_provenance(
        self,
    ):
        run = self.lookup()
        self.review(run)
        before = geometry_revision(self.case, self.address_trip)
        self.lookup(complete=False)
        self.assertNotEqual(before, geometry_revision(self.case, self.address_trip))
        self.assertEqual(self.positions()["positions"][0]["position"], [43.65, -79.39])
        # Invalid execution snapshots cannot supply a retained manual choice.
        AnalysisRun.objects.exclude(pk=run.pk).update(operation="location_quality")
        for values in (
            {"external_processing": True},
            {"method_version": "legacy"},
            {"parameters": {"reverse": False}},
        ):
            saved = {key: getattr(run, key) for key in values}
            AnalysisRun.objects.filter(pk=run.pk).update(**values)
            self.assertIsNone(self.positions()["positions"][0]["position"])
            AnalysisRun.objects.filter(pk=run.pk).update(**saved)

    def test_clear_and_flagged_assessments_have_distinct_route_positions(self):
        clear_source, flagged_source, _ = self.addresses
        run = self.lookup(source=clear_source)
        flagged_run = self.lookup(source=flagged_source)
        before = self.positions()
        self.assessment(
            run,
            clear_source,
            outcome="clear",
            reason="postal_checked",
            position=[43.65, -79.39],
        )
        flagged = self.assessment(
            flagged_run,
            flagged_source,
            outcome="flagged",
            reason="postal_disagrees",
            position=[43.66, -79.40],
        )
        after = self.positions()
        self.assertNotEqual(before["revision"], after["revision"])
        first, second, third = after["positions"]
        self.assertEqual(first["position"], [43.65, -79.39])
        self.assertTrue(first["connect"])
        self.assertEqual(first["kind"], "estimate")
        self.assertIsNone(second["position"])
        self.assertEqual(second["flag_position"], [43.66, -79.40])
        self.assertFalse(second["connect"])
        self.assertEqual(second["kind"], "flagged")
        self.assertIsNone(third["position"])
        self.assertIsNone(third["flag_position"])
        self.assertFalse(run.result.reviews.exists())
        review_url = trip_address_review_url(
            self.case.pk, flagged.pk, self.address_trip.pk, flagged_source.pk
        )
        self.assertEqual(second["url"], review_url)
        detail = self.client.get(self.address_url)
        self.assertContains(detail, "The local register gives a different postal code.")
        self.assertContains(detail, f'href="{escape(review_url)}">Review address</a>')
        self.assertContains(detail, flagged_source.address)

    def test_explicit_clear_does_not_fall_back_to_newer_automatic_estimate(self):
        old = self.lookup()
        self.review(old)
        self.review(old, decision="unresolved")
        new = self.lookup()
        automatic = self.assessment(
            new,
            self.addresses[0],
            outcome="clear",
            reason="clear",
            position=[43.65, -79.39],
        )
        first = self.positions()["positions"][0]
        self.assertIsNone(first["position"])
        self.assertIsNone(first["flag_position"])
        self.assertEqual(first["label"], "Address estimate cleared")
        # The new result maps only after another explicit choice.
        self.review(new)
        selected = self.positions()["positions"][0]
        self.assertEqual(selected["label"], "Selected address estimate")
        self.assertEqual(selected["position"], automatic.position)

    def test_reported_and_polar_coordinates_preserve_originals(
        self,
    ):
        inputs = list(trip_sources(self.case, self.trip))
        with patch("geo.trip_geometry.latest_local_run") as lookups:
            positions = source_positions(self.case, inputs)
        lookups.assert_not_called()
        self.assertEqual(positions[0]["position"], [43.64, -79.38])
        inputs[0].snapshot = inputs[0].snapshot | {"latitude": "90"}
        rows = source_positions(self.case, inputs[:1])
        self.assertIsNone(rows[0]["position"])
        self.assertEqual(rows[0]["position_label"], "Outside map display range")

    def test_bad_cursor_and_changed_revision_are_recoverable(self):
        self.assertEqual(
            self.client.get(
                self.address_url, {"cursor": "-1"}, HTTP_ACCEPT="application/json"
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.get(
                self.address_url, {"cursor": "x" * 500}, HTTP_ACCEPT="application/json"
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.get(
                self.address_url,
                {"revision": "changed"},
                HTTP_ACCEPT="application/json",
            ).status_code,
            409,
        )

    def test_disabled_lookup_explains_unresolved_sources_but_keeps_retained_estimates(
        self,
    ):
        with override_settings(PANDECT_GEOCODER_LOCAL=False, PANDECT_GEOCODER_URL=""):
            self.assertEqual(
                self.positions()["positions"][0]["label"],
                "Local address lookup is not configured",
            )
        run = self.lookup()
        self.review(run)
        with override_settings(PANDECT_GEOCODER_LOCAL=False, PANDECT_GEOCODER_URL=""):
            positions = self.positions()["positions"]
        self.assertEqual(positions[0]["position"], [43.65, -79.39])
        self.assertEqual(
            positions[1]["label"], "Local address lookup is not configured"
        )
