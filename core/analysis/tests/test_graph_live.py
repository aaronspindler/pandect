"""Live responses pair current graph links with the revision they describe."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import UUID

from django.db import transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from cases.models import CaseActivity, CaseMembership
from core.analysis.catalogue import project_result
from core.analysis.graph import FINDINGS_PER_PAGE
from core.analysis.graph_groups import PAGE_SIZE
from core.analysis.source_selection import snapshot_source_references
from core.models import AnalysisResult, AnalysisRun
from core.tests.testing import EvidenceViewTestMixin
from geo.models import PointOfInterest, VehicleLocationEvidence
from people.models import Person
from phone.models import TextMessageEvidence
from text.models import TextEvidence

LIVE = {"X-Pandect-Live": "graph"}


def publish(case, record, *, count=1, **parameters):
    inputs = snapshot_source_references(case, [{"kind": "text", "id": record.pk}])
    run = AnalysisRun.objects.create(
        case=case,
        requested_by=case.owner,
        operation="entities",
        method_version="1",
        status="complete",
        inputs=inputs,
        parameters=parameters,
    )
    items = [
        {"label": f"Indicator {i + 1}", "source_ids": [inputs[0]["id"]]}
        for i in range(count)
    ]
    result = AnalysisResult.objects.create(case=case, run=run, data={"items": items})
    project_result(result)
    return result


@override_settings(PANDECT_AIRGAP=True)
class LiveGraphTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.graph = reverse("core:analysis:graph", args=[self.case.pk])
        self.activity = reverse("cases:activity", args=[self.case.pk])
        self.login("viewer")

    def record(self, title="Earlier account"):
        return TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.case.owner,
            title=title,
            body="A synthetic note.",
        )

    def selected(self):
        response = self.client.get(self.graph)
        return next(iter(response.context["groups"]))["edges"][0]["url"]

    def snapshot(self):
        return self.client.get(self.activity).json()["versions"]

    def test_reader_follows_current_position_and_loses_superseded_content(self):
        note = self.record()
        publish(self.case, note)
        url = self.selected()
        publish(self.case, self.record("Later account"), count=FINDINGS_PER_PAGE + 1)
        newer = self.client.get(url, headers=LIVE)
        self.assertEqual(newer.status_code, 200)
        self.assertEqual(newer["X-Pandect-Live"], "graph")
        self.assertIn("X-Pandect-Live", newer["Vary"])
        self.assertIn("no-store", newer["Cache-Control"])
        self.assertEqual(newer.context["case_activity_versions"], self.snapshot())
        self.assertEqual(newer.context["page"].number, 2)
        self.assertIn("page=2", newer.context["reader"]["retry_url"])
        self.assertEqual(newer.context["reader"]["source_title"], note.title)
        publish(self.case, note, count=0)
        gone = self.client.get(url, headers=LIVE)
        self.assertEqual(gone.status_code, 200)
        self.assertEqual(gone["X-Pandect-Graph-Reset"], "1")
        self.assertNotContains(gone, note.title)
        self.assertIsNone(gone.context["reader"])
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_archive_invalidates_reader_but_lost_access_withholds_entire_graph(self):
        note = self.record()
        publish(self.case, note)
        url = self.selected()
        TextEvidence.objects.filter(pk=note.pk).update(
            is_archived=True,
            archive_changed_by=self.case.owner,
            archive_changed_at=timezone.now(),
        )
        gone = self.client.get(url, headers=LIVE)
        self.assertNotContains(gone, note.title)
        self.assertEqual(gone["X-Pandect-Graph-Reset"], "1")
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        for target in (self.graph, url):
            self.assertEqual(self.client.get(target, headers=LIVE).status_code, 404)

    def test_concurrent_commit_or_role_change_discards_the_entire_response(self):
        from core.analysis.graph import _reader

        note = self.record()
        publish(self.case, note)
        url = self.selected()

        def change(*args):
            result = _reader(*args)
            self.record("Changed during rendering")
            return result

        with patch("core.analysis.graph._reader", side_effect=change):
            outdated = self.client.get(url, headers=LIVE)
        self.assertEqual(outdated.status_code, 409)
        self.assertNotIn(note.title.encode(), outdated.content)

        def downgrade(*args):
            CaseMembership.objects.filter(
                case=self.case, user=self.users["editor"]
            ).update(role="viewer")
            return _reader(*args)

        self.login("editor")
        with patch("core.analysis.graph._reader", side_effect=downgrade):
            response = self.client.get(url, headers=LIVE)
        self.assertEqual(response.status_code, 403)
        self.assertNotIn(note.title.encode(), response.content)
        self.login("viewer")

        def revoke(*args):
            CaseMembership.objects.filter(
                case=self.case, user=self.users["viewer"]
            ).delete()
            return _reader(*args)

        with patch("core.analysis.graph._reader", side_effect=revoke):
            self.assertEqual(self.client.get(url, headers=LIVE).status_code, 404)

    def test_poi_activity_advances_inside_each_write_and_rolls_back(self):
        person = Person.objects.create(case=self.case, first_name="Separate")
        previous = self.snapshot()
        initial = CaseActivity.objects.get(case=self.case).search
        self.assertEqual(previous["search"], initial)
        with transaction.atomic():
            poi = PointOfInterest.objects.create(
                person=self.person, created_by=self.case.owner, latitude=1, longitude=2
            )
            self.assertEqual(self.snapshot()["search"], initial + 1)
            poi.kind = "work"
            poi.save(update_fields=["kind"])
            self.assertEqual(self.snapshot()["search"], initial + 2)
            PointOfInterest.objects.filter(pk=poi.pk).update(person=person)
            self.assertEqual(self.snapshot()["search"], initial + 3)
            poi.delete()
            self.assertEqual(self.snapshot()["search"], initial + 4)
            transaction.set_rollback(True)
        self.assertEqual(self.snapshot(), previous)

    def test_poi_selection_moves_with_the_ordered_list_and_recovers_to_places(self):
        poi = PointOfInterest.objects.create(
            id=UUID(int=100),
            person=self.person,
            created_by=self.case.owner,
            latitude=1,
            longitude=2,
        )
        params = {"view": "list", "section": "places", "group": "poi"}
        headers = LIVE | {"X-Pandect-Graph-Record": str(poi.pk)}
        self.assertContains(
            self.client.get(self.graph, params, headers=headers),
            f'id="record-{poi.pk}"',
        )
        PointOfInterest.objects.bulk_create(
            [
                PointOfInterest(
                    id=UUID(int=i + 1),
                    person=self.person,
                    created_by=self.case.owner,
                    latitude=3,
                    longitude=4,
                )
                for i in range(PAGE_SIZE)
            ]
        )
        response = self.client.get(self.graph, params, headers=headers)
        self.assertEqual(response.context["pois"].number, 2)
        self.assertEqual(list(response.context["pois"]), [poi])
        PointOfInterest.objects.filter(person__case=self.case).delete()
        reset = self.client.get(self.graph, params, headers=headers)
        self.assertEqual(reset["X-Pandect-Graph-Reset"], "1")
        self.assertEqual(reset.context["section"], "places")
        self.assertNotContains(reset, f'id="record-{poi.pk}"')

    def test_vehicle_branch_follows_time_then_uuid_within_the_day(self):
        stamp = datetime(2026, 7, 10, 14, tzinfo=UTC)
        for i in range(PAGE_SIZE + 1):
            VehicleLocationEvidence.objects.create(
                id=UUID(int=i + 1),
                case=self.case,
                vehicle=self.vehicle,
                uploaded_by=self.case.owner,
                title=f"Gate {i}",
                address="West entrance",
                observed_at=stamp if i < 2 else stamp - timedelta(seconds=i),
            )
        params = {
            "view": "list",
            "section": "vehicles",
            "group": self.vehicle.pk,
            "day": "2026-07-10",
        }
        selected = UUID(int=2)
        headers = LIVE | {"X-Pandect-Graph-Record": str(selected)}
        response = self.client.get(self.graph, params, headers=headers)
        self.assertIn("X-Pandect-Graph-Record", response["Vary"])
        self.assertEqual(response.context["records"].number, 2)
        self.assertEqual(response.context["records"][0]["id"], selected)
        other = self.client.get(
            self.graph,
            params,
            headers=LIVE | {"X-Pandect-Graph-Record": str(self.person.pk)},
        )
        self.assertEqual(other.context["records"].number, 1)

    def test_day_branch_follows_message_across_page_break(self):
        base = datetime(2026, 7, 10, 14, tzinfo=UTC)

        def message(stamp):
            return TextMessageEvidence.objects.create(
                case=self.case,
                uploaded_by=self.case.owner,
                title="Report",
                sender=self.person,
                recipient=self.person,
                body="Check later",
                occurred_at=stamp,
            )

        last = message(base)
        params = {"view": "groups", "section": "conversations"}
        (group,) = self.client.get(self.graph, params).context["groups"]
        params.update(group=group.key)
        (day,) = self.client.get(self.graph, params).context["days"]
        for i in range(PAGE_SIZE):
            message(base - timedelta(seconds=i + 1))
        response = self.client.get(
            self.graph,
            params | {"day": day["key"]},
            headers=LIVE | {"X-Pandect-Graph-Record": str(last.pk)},
        )
        self.assertEqual(response.context["records"].number, 2)
        self.assertEqual(response.context["records"][0]["id"], last.pk)
        self.assertEqual(response.context["day"]["total"], PAGE_SIZE + 1)
