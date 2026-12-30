"""Exercise the real private download and worker, with only the map reply faked."""

from unittest.mock import patch

from django.core.exceptions import PermissionDenied
from django.test import TestCase, override_settings
from django.urls import reverse

from cases.models import CaseMembership
from cases.permissions import get_case
from core.analysis.services import start_run
from core.analysis.worker import process_run
from core.tests.testing import EvidenceViewTestMixin
from geo.analysis.external.geographic_context import ContextClient
from geo.models import LocationEvidence
from geo.tests.test_geographic_context import MAP_SETTINGS
from geo.tests.venue_examples import ORIGIN, pair
from geo.tests.venue_history import Snapshot, compare


@override_settings(
    **MAP_SETTINGS, PANDECT_MAP_CONTEXT_LOCAL=True, PANDECT_MAP_TILE_URL=""
)
class VenueReferenceTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.observation = LocationEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Observation L-17",
            latitude=str(ORIGIN[0]),
            longitude=str(ORIGIN[1]),
        )

    def retain(self, sample):
        run, _ = start_run(
            self.users["owner"],
            self.case.pk,
            "geographic_context",
            [{"kind": "location", "id": str(self.observation.pk)}],
            parameters={"context_as_of": sample.metadata["requested_as_of"]},
        )
        with patch.object(ContextClient, "lookup", return_value=sample.raw) as lookup:
            process_run(str(run.pk))
        run.refresh_from_db()
        self.assertEqual(run.status, "complete", run.error_code)
        lookup.assert_called_once_with(sample.metadata["query"])
        ref = run.result.artifacts.get()
        self.assertEqual(ref.sha256, sample.sha256)
        self.assertEqual(ref.metadata["source_ids"], [run.inputs[0]["id"]])
        self.assertEqual(run.inputs[0]["evidence_id"], str(self.observation.pk))
        return ref

    def download(self, ref, case):
        return self.client.get(
            reverse(
                "core:analysis:artifact",
                kwargs={
                    "case_id": case.pk,
                    "run_id": ref.result.run_id,
                    "artifact_id": ref.pk,
                },
            )
        )

    def test_authorized_dated_pair_requires_current_access_and_intact_sources(self):
        with (
            patch("socket.getaddrinfo", side_effect=AssertionError("DNS")),
            patch("socket.socket.connect", side_effect=AssertionError("network")),
        ):
            refs = [self.retain(s) for s in pair()]
            self.login("outsider")
            for ref in refs:
                self.assertEqual(self.download(ref, self.other_case).status_code, 404)
            self.login("viewer")
            with self.assertRaises(PermissionDenied):
                get_case(self.users["viewer"], self.case.pk, edit=True)
            opened = []
            for ref in refs:
                reply = self.download(ref, self.case)
                self.assertEqual(reply.status_code, 200)
                self.assertIn("no-store", reply["Cache-Control"])
                opened.append(
                    Snapshot(
                        str(ref.case_id),
                        str(ref.pk),
                        ref.metadata,
                        reply.content,
                        ref.sha256,
                        ref.result.data["outcome"] == "complete",
                    )
                )
                self.assertEqual(self.download(ref, self.other_case).status_code, 404)
            actual = compare(*opened)
            self.assertEqual(actual, compare(*pair()))
            CaseMembership.objects.filter(
                case=self.case, user=self.users["viewer"]
            ).delete()
            for ref in refs:
                self.assertEqual(self.download(ref, self.case).status_code, 404)
            self.login("editor")
            self.assertEqual(self.download(refs[0], self.case).status_code, 200)
            with refs[1].file.open("wb") as original:
                original.write(b"{}")
            self.assertEqual(self.download(refs[1], self.case).status_code, 404)
            LocationEvidence.objects.filter(pk=self.observation.pk).update(
                sha256="e" * 64
            )
            self.assertEqual(self.download(refs[0], self.case).status_code, 404)
