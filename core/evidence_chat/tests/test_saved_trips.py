from datetime import UTC, datetime, timedelta

from django.test import TestCase, override_settings
from django.utils import timezone

from core.evidence_chat import corpus
from core.evidence_chat.corpus_navigation import linked_materials
from core.evidence_chat.trips import read_trip_material
from core.tests.testing import EvidenceViewTestMixin
from geo.models import VehicleLocationEvidence
from geo.trip_citations import citation_trips
from geo.trip_jobs import process_trips
from geo.trip_models import VehicleTripSource
from geo.trip_processing import prepare_case_trips
from phone.models import TextMessageEvidence

START = datetime(2026, 4, 12, 12, tzinfo=UTC)


@override_settings(PANDECT_GEOCODER_LOCAL=False)
class SavedTripChatTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.locations = [
            VehicleLocationEvidence.objects.create(
                case=self.case,
                uploaded_by=self.users["owner"],
                vehicle=self.vehicle,
                title=address,
                address=address,
                latitude=None,
                longitude=None,
                observed_at=START + timedelta(minutes=index * 5),
            )
            for index, address in enumerate(("Hill Street", "East Avenue", "Pier Road"))
        ]
        self.message = TextMessageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            sender=self.person,
            recipient=self.person,
            title="Delivery",
            body="The parcel is at the dock.",
            occurred_at=START + timedelta(minutes=9),
        )
        self.generation = self.publish(
            prepare_case_trips(self.users["owner"], self.case.pk)[0]
        )

    def publish(self, generation):
        for _ in range(4):
            process_trips(str(generation.pk), str(generation.token))
            generation.refresh_from_db()
            if generation.status == "complete":
                break
        self.assertEqual(generation.status, "complete", generation.error_code)
        return generation

    def test_outside_interval_and_mismatched_membership_are_excluded(self):
        late = TextMessageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            sender=self.person,
            recipient=self.person,
            title="Delivery",
            body="Dinner confirmed.",
            occurred_at=START + timedelta(days=1),
        )
        material = read_trip_material(
            self.case,
            citation_trips(self.case).get().pk,
            0,
            corpus.MAX_WINDOW,
            through=timezone.now(),
        )
        linked = linked_materials(
            self.case,
            material.locator,
            "What messages were nearby?",
            through=timezone.now(),
            filters={},
        )
        ids = {
            link.locator["pk"]
            for link in linked
            if link.locator["kind"] == "text-message"
        }
        self.assertIn(str(self.message.pk), ids)
        self.assertNotIn(str(late.pk), ids)
        self.assertIsNone(corpus.read_window(self.other_case, material.locator))
        self.assertIsNone(
            corpus.read_window(self.case, material.locator | {"start_at": "altered"})
        )
        item = self.generation.inputs.get(observation=self.locations[1])
        corrupt = VehicleTripSource.objects.create(
            case=self.other_case, trip_id=material.locator["pk"], input=item, ordinal=99
        )
        self.assertIsNone(corpus.read_window(self.case, material.locator))
        corrupt.delete()
        self.generation.inputs.filter(pk=item.pk).update(
            snapshot=item.snapshot | {"address": "Other"}
        )
        self.assertIsNone(corpus.read_window(self.case, material.locator))
