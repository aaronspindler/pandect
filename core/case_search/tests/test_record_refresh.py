from datetime import timedelta
from decimal import Decimal

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.forms.models import model_to_dict
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from cases.models import Case
from core.analysis.source_selection import snapshot_sources
from core.case_search import material
from core.case_search.tests.fixtures import indexed
from core.models import (
    AnalysisResult,
    AnalysisRun,
    HostedSearchIndex,
    HostedSearchItem,
    HostedSearchSource,
)
from geo.models import PersonLocationEvidence, PointOfInterest, VehicleLocationEvidence
from geo.poi_forms import PointOfInterestForm
from geo.trip_jobs import process_trips
from geo.trip_processing import prepare_case_trips
from people.forms import PersonForm
from people.models import Person
from phone.models import PhoneCallEvidence, TextMessageEvidence
from socialmedia.forms import SocialAccountForm
from socialmedia.models import SocialAccount
from text.models import TextEvidence
from vehicle.forms import VehicleForm
from vehicle.models import Vehicle


class RecordRefreshTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = get_user_model().objects.create_user(
            username="record-refresh", email="record-refresh@example.test"
        )
        EmailAddress.objects.create(
            user=cls.owner, email=cls.owner.email, verified=True, primary=True
        )
        cls.case = Case.objects.create(owner=cls.owner, name="Synthetic record case")
        cls.person = Person.objects.create(case=cls.case, first_name="First")
        cls.other_person = Person.objects.create(case=cls.case, first_name="Other")
        cls.vehicle = Vehicle.objects.create(
            case=cls.case, model="Fleet One", year=2020
        )
        cls.poi = PointOfInterest.objects.create(
            person=cls.person,
            created_by=cls.owner,
            latitude=Decimal("43.000000"),
            longitude=Decimal("-79.000000"),
        )
        cls.account = SocialAccount.objects.create(
            person=cls.person, platform="Synthetic", username="account"
        )
        cls.text = TextEvidence.objects.create(
            case=cls.case, uploaded_by=cls.owner, title="Unrelated text", body="Test"
        )

    def current_index(self):
        index = HostedSearchIndex.objects.get(case_key=self.case.pk)
        index.phase = len(material.surfaces())
        index.save(update_fields=["phase"])
        return index

    def dirty_sources(self, index):
        return set(
            HostedSearchSource.objects.filter(index=index, dirty=True).values_list(
                "surface", "kind", "source_key"
            )
        )

    def test_unchanged_record_forms_preserve_search_receipts(self):
        self.client.force_login(self.owner)
        cases = (
            ("record", "person", self.person, PersonForm, "people:edit", ()),
            ("record", "vehicle", self.vehicle, VehicleForm, "vehicle:edit", ()),
            ("record", "poi", self.poi, PointOfInterestForm, "geo:poi_edit", ()),
            (
                "social",
                "person",
                self.account,
                SocialAccountForm,
                "socialmedia:social_account_edit",
                (self.person.pk,),
            ),
        )
        with indexed(
            self.case, [(surface, kind, row.pk) for surface, kind, row, *_ in cases]
        ):
            index = self.current_index()
            receipts = HostedSearchItem.objects.filter(source__index=index)
            for receipt in receipts:
                receipt.remote_id = receipt.pk.hex
                receipt.save(update_fields=("remote_id",))
            before = set(receipts.values_list("pk", "remote_id", "version", "status"))
            for _, _, row, form, view, prefix in cases:
                with self.subTest(view=view):
                    stamp = row.updated_at
                    data = model_to_dict(row, fields=form._meta.fields)
                    if form is PointOfInterestForm:
                        data["custom_label"] = "Discarded for a standard POI type"
                    response = self.client.post(
                        reverse(view, args=(self.case.pk, *prefix, row.pk)),
                        data | {"revision": form.revision_for(row)},
                    )
                    self.assertEqual(response.status_code, 302)
                    row.refresh_from_db()
                    self.assertEqual(row.updated_at, stamp)
            self.assertEqual(
                set(receipts.values_list("pk", "remote_id", "version", "status")),
                before,
            )
            self.assertFalse(self.dirty_sources(index))
            index.refresh_from_db()
            self.assertEqual(index.status, "ready")

    def test_person_rename_refreshes_active_material_that_uses_the_name(self):
        common = {"case": self.case, "uploaded_by": self.owner}
        communication = common | {"sender": self.other_person, "recipient": self.person}
        message = TextMessageEvidence.objects.create(
            **communication, title="Synthetic message", body="Test message"
        )
        hidden = TextMessageEvidence.objects.create(
            **communication,
            title="Archived message",
            body="Test archived message",
            is_archived=True,
            archive_changed_at=timezone.now(),
            archive_changed_by=self.owner,
        )
        call = PhoneCallEvidence.objects.create(**communication, title="Synthetic call")
        location = PersonLocationEvidence.objects.create(
            **common,
            person=self.person,
            title="Synthetic location",
            address="1 Example",
        )
        run = AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.owner,
            operation="comm_patterns",
            method_version="2",
            status="complete",
            inputs=snapshot_sources(
                self.case, [{"kind": "text-message", "id": message.pk}]
            ),
        )
        report = AnalysisResult.objects.create(
            case=self.case,
            run=run,
            data={
                "metrics": {
                    "records": 1,
                    "timed_records": 0,
                    "response_interval_count": 0,
                },
            },
        )
        affected = {
            ("record", "person", self.person.pk),
            ("record", "poi", self.poi.pk),
            ("social", "person", self.account.pk),
            ("original", "text-message", message.pk),
            ("original", "phone-call", call.pk),
            ("original", "person-location", location.pk),
            ("report", "", report.pk),
        }
        with indexed(
            self.case,
            affected
            | {
                ("record", "person", self.other_person.pk),
                ("original", "text-message", hidden.pk),
                ("original", "text", self.text.pk),
            },
        ):
            index = self.current_index()
            self.person.first_name = "Updated display name"
            self.person.save(update_fields=("first_name", "updated_at"))
            self.assertEqual(self.dirty_sources(index), affected)
            report_source = HostedSearchSource.objects.get(
                index=index, source_key=report.pk
            )
            self.assertIn(
                "Updated display name", material.read(self.case, report_source).text
            )
            index.refresh_from_db()
            self.assertEqual(index.phase, len(material.surfaces()))

    def test_unchanged_admin_forms_preserve_search_sources(self):
        self.owner.is_staff = self.owner.is_superuser = True
        self.owner.save(update_fields=("is_staff", "is_superuser"))
        self.client.force_login(self.owner)
        forms = (
            ("person", self.person, PersonForm, "admin:people_person_change"),
            ("vehicle", self.vehicle, VehicleForm, "admin:vehicle_vehicle_change"),
        )
        with indexed(
            self.case, [("record", kind, row.pk) for kind, row, _, _ in forms]
        ):
            index = self.current_index()
            for kind, row, form, view in forms:
                with self.subTest(kind=kind):
                    stamp = row.updated_at
                    response = self.client.post(
                        reverse(view, args=(row.pk,)),
                        model_to_dict(row, fields=form._meta.fields)
                        | {"_save": "Save"},
                    )
                    self.assertEqual(response.status_code, 302)
                    row.refresh_from_db()
                    self.assertEqual(row.updated_at, stamp)
            self.assertFalse(self.dirty_sources(index))

    def test_partial_edit_compares_only_persisted_label_fields(self):
        affected = ("record", "person", self.person.pk)
        dependent = ("record", "poi", self.poi.pk)
        with indexed(self.case, (affected, dependent)):
            index = self.current_index()
            self.person.first_name = "Unsaved name"
            self.person.notes = "Retained note"
            self.person.save(update_fields=("notes", "updated_at"))
            self.assertEqual(self.dirty_sources(index), {affected})

    def test_vehicle_rename_refreshes_linked_observations_and_published_trip(self):
        observations = []
        first = timezone.now() - timedelta(hours=1)
        for ordinal in range(2):
            observations.append(
                VehicleLocationEvidence.objects.create(
                    case=self.case,
                    uploaded_by=self.owner,
                    vehicle=self.vehicle,
                    title=f"Synthetic observation {ordinal}",
                    address=f"{ordinal + 1} Example",
                    observed_at=first + timedelta(minutes=ordinal),
                )
            )
        (generation,) = prepare_case_trips(
            self.owner, self.case.pk, vehicle_ids=[self.vehicle.pk]
        )
        for _ in range(3):
            if generation.status != "queued":
                break
            process_trips(generation.pk, generation.token)
            generation.refresh_from_db()
        self.assertEqual(generation.status, "complete", generation.error_code)
        trip = generation.trips.get(kind="trip", evidence_state="active")
        affected = {
            ("record", "vehicle", self.vehicle.pk),
            ("trip", "possible-trip", trip.pk),
            *(("original", "vehicle-location", row.pk) for row in observations),
        }
        with indexed(self.case, affected | {("original", "text", self.text.pk)}):
            index = self.current_index()
            self.vehicle.model = "Fleet Two"
            self.vehicle.save(update_fields=("model", "updated_at"))
            self.assertEqual(self.dirty_sources(index), affected)
            index.refresh_from_db()
            self.assertEqual(index.phase, len(material.surfaces()))
