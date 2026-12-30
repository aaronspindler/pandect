"""Fictional roster. A name and a scheduled time do not establish a trip."""

from copy import deepcopy
from datetime import timedelta
from io import BytesIO
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db.models import RestrictedError
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from cases.models import CaseMembership
from cases.transfer_graph import capture
from cases.transfer_large_records import DiskRecords
from cases.transfer_records import GraphError
from cases.transfer_validation import validate, validate_files
from core.analysis.errors import AnalysisError
from core.evidence.deletion import execute_deletion, plan_deletion
from core.evidence.queries import person_evidence
from core.evidence.retention import set_evidence_archive
from core.r2_storage import PrivateR2Storage
from core.tests.test_r2_storage import ACCOUNT_ID, BUCKET, ObjectResponse
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence, TravelerLink, TravelManifest
from document.travel_manifest import MAX_BYTES, parse
from people.models import Person

HEADER = b"Reference,Traveler,From,To,Departure,Arrival\r\n"
FIRST = b'00087,"Lee, Mara",Harbour,,2026-07-05,2026-07-06T01:15+05:30\r\n'
SECOND = b'=2+2,"Lee, Marah",<Dock>,East,2026-07-05T19:00Z,2026-07-05T20:00Z\r\n'
UNCLEAR = b"00219,Jay,East,Ferry,07/08/2026,\r\n"
MISSING = b"00310,,East,Ferry,2026-07-05,\r\n"
MANIFEST = HEADER + FIRST + SECOND + UNCLEAR + MISSING


class ManifestProfileTests(SimpleTestCase):
    def test_literals_precision_and_explicit_offset(self):
        first, second, unclear, missing = parse(b"\xef\xbb\xbf" + MANIFEST)
        self.assertEqual(first["cells"][:4], ["00087", "Lee, Mara", "Harbour", ""])
        self.assertEqual(first["departure"], "2026-07-05")
        self.assertEqual(first["arrival"], "2026-07-05T19:45Z")
        self.assertEqual(second["cells"][:3], ["=2+2", "Lee, Marah", "<Dock>"])
        self.assertEqual(
            [r["status"] for r in (first, second, unclear, missing)],
            ["Included", "Included", "Held", "Rejected"],
        )

    def test_no_guessing_local_time_offset_or_invalid_calendar_values(self):
        for value in (
            "",
            "2024-02-30",
            "2026-07-04 23:00",
            "2026-07-04T12:30",
            "2026-07-04T00:30-00:00",
            "2026-07-04T24:00Z",
            "2026-07-04T10:30+14:01",
            "2026-07-04T10:30+05:60",
            "2026-07-04T10:30:60Z",
            "0001-01-01T00:00+01:00",
            "9999-12-31T23:59-01:00",
            "20260704",
            "2026-07-04T09:30:12.123Z",
        ):
            with self.subTest(value=value):
                (row,) = parse(HEADER + f"00012,Mara,A,B,{value},".encode())
                self.assertEqual(row["status"], "Held")
                self.assertEqual(row["cells"][4], value)
        (row,) = parse(HEADER + b"1,Jo,A,B,2024-02-29T23:30:00-03:00,2024-03-01T01:00Z")
        self.assertEqual(row["departure"], "2024-03-01T02:30:00Z")
        self.assertEqual(row["status"], "Held")

    def test_exact_limits_and_invalid_files(self):
        self.assertEqual(len(parse(HEADER + FIRST * 25)), 25)
        self.assertEqual(
            parse(HEADER + FIRST.replace(b"Harbour", b"x" * 160))[0]["cells"][2],
            "x" * 160,
        )
        for data in (
            b"",
            HEADER,
            HEADER + FIRST * 26,
            MANIFEST + b"\n",
            b"x" * (MAX_BYTES + 1),
            HEADER + FIRST.replace(b"Harbour", b"x" * 161),
            MANIFEST.replace(b"Traveler", b"Reference"),
            HEADER + b"1,2",
            HEADER + b"1,2,3,4,5,6,7",
            HEADER + FIRST.replace(b"Mara", b"M\nara"),
            HEADER + FIRST.replace(b"Harbour", b"\xff"),
            HEADER + FIRST.replace(b"Harbour", b"\0"),
            HEADER + b'1,"unclosed,A,B,2026-01-01,',
            HEADER + b'1,"Bad"quote,A,B,2026-01-01,',
        ):
            with self.subTest(size=len(data)), self.assertRaises(ValidationError):
                parse(data)


def decisions(response, person):
    return {
        "revision": response.context["revision"],
        "row-2": str(person.pk),
        "row-3": "include",
        "confirm": "on",
    }


class ManifestReviewTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.login("editor")
        self.document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.case.owner,
            title="Harbour service",
            file=SimpleUploadedFile("roster.CSV", MANIFEST),
        )
        self.review = reverse(
            "core:evidence:travel_manifest", args=[self.case.pk, self.document.pk]
        )
        self.original = self.url("detail", self.document, "document")

    def submission(self):
        preview = self.client.get(self.review)
        self.assertEqual(preview.status_code, 200)
        return decisions(preview, self.person)

    def publish(self, **overrides):
        data = self.submission() | overrides
        self.assertRedirects(self.client.post(self.review, data), self.review)
        return data

    def test_preview_only_then_link_one_person_and_retry(self):
        self.assertContains(self.client.get(self.original), self.review)
        preview = self.client.get(self.review)
        self.assertContains(preview, "2 ready")
        self.assertContains(preview, "Calendar date only")
        self.assertContains(preview, "2026-07-05T19:45Z")
        self.assertContains(preview, "&lt;Dock&gt;")
        self.assertNotContains(preview, "<Dock>")
        self.assertFalse(TravelManifest.objects.exists())
        self.assertFalse(TravelerLink.objects.exists())
        data = self.publish()
        self.assertRedirects(self.client.post(self.review, data), self.review)
        saved = TravelManifest.objects.get()
        self.assertEqual(saved.source_sha256, self.document.sha256)
        self.assertEqual(saved.reviewed_by, self.users["editor"])
        self.assertEqual(saved.rows, parse(MANIFEST))
        link = TravelerLink.objects.get()
        self.assertEqual(
            (link.source_row, link.person, link.manifest), (2, self.person, saved)
        )
        self.assertEqual(Person.objects.filter(case=self.case).count(), 1)
        self.assertEqual(
            person_evidence(DocumentEvidence.objects.all(), self.person).get(),
            self.document,
        )
        self.login("viewer")
        self.assertContains(self.client.get(self.original), "View travel manifest")
        result = self.client.get(self.review)
        for text in (
            "2 published",
            "Lee, Mara",
            "Lee, Marah",
            "00087",
            "No person linked",
            "row-2-column-6",
            "2026-07-06T01:15+05:30",
            "2026-07-05T19:45Z",
            "07/08/2026",
        ):
            self.assertContains(result, text)
        self.assertNotContains(result, "Publish manifest")
        self.assertContains(
            self.client.get(result.context["entries"][0]["person_url"]),
            "Back to travel manifest",
        )
        self.assertEqual(self.client.post(self.review, data).status_code, 403)
        self.login("outsider")
        self.assertEqual(self.client.get(self.review).status_code, 404)

    def test_require_confirmation_and_explicit_eligible_rows_in_one_case(self):
        foreign = Person.objects.create(case=self.other_case, first_name="Foreign")
        self.assertNotContains(self.client.get(self.review), "Foreign")
        data = self.submission()
        for invalid in (
            {"confirm": ""},
            {"row-2": ""},
            {"row-2": str(foreign.pk)},
            {"row-4": str(self.person.pk)},
            {"row-3": ["hold", "include"]},
            {"row-2": "hold", "row-3": "hold"},
        ):
            with self.subTest(invalid=invalid):
                self.assertEqual(
                    self.client.post(self.review, data | invalid).status_code, 400
                )
        self.assertEqual(
            self.client.post(self.review, data | {"revision": "wrong"}).status_code, 409
        )
        self.assertFalse(TravelManifest.objects.exists())
        self.login("viewer")
        self.assertEqual(self.client.get(self.review).status_code, 404)
        self.login("owner")
        self.assertEqual(self.client.post(self.review, data).status_code, 409)
        self.assertFalse(TravelManifest.objects.exists())

    def test_same_name_choices_and_stale_roster_need_fresh_confirmation(self):
        other = Person.objects.create(case=self.case, first_name=self.person.first_name)
        page = self.client.get(self.review)
        for person in (self.person, other):
            self.assertContains(page, str(person.pk)[:8])
        data = decisions(page, other)
        other.last_name = "Edited"
        other.save()
        stale = self.client.post(self.review, data)
        self.assertContains(stale, "Check the latest preview", status_code=409)
        self.assertFalse(stale.context["form"]["confirm"].value())
        self.assertEqual(stale.context["form"]["row-2"].value(), str(other.pk))
        self.assertNotEqual(stale.context["revision"], data["revision"])
        self.assertFalse(TravelManifest.objects.exists())
        self.publish(**{"row-3": "hold"})
        self.assertContains(self.client.get(self.review), "Held by the reviewer.")
        self.assertContains(
            self.client.post(self.review, data), "already published", status_code=409
        )
        self.assertEqual(TravelerLink.objects.get().person, self.person)
        self.assertFalse(
            person_evidence(DocumentEvidence.objects.all(), other).exists()
        )

    def test_verify_again_and_never_reveal_changed_or_unavailable_rows(self):
        data = self.submission()
        with patch(
            "document.manifest_views.read_source",
            side_effect=AnalysisError("preview_busy"),
        ):
            self.assertContains(
                self.client.post(self.review, data), "busy", status_code=409
            )
        self.assertFalse(TravelManifest.objects.exists())
        self.publish()
        with self.document.file.open("wb") as file:
            file.write(MANIFEST.replace(b"Mara", b"Raya"))
        result = self.client.get(self.review)
        self.assertContains(result, "could not be verified", status_code=409)
        self.assertNotContains(result, "Mara", status_code=409)
        self.assertNotContains(result, "Raya", status_code=409)

    def test_revocation_while_reading_blocks_publication_and_disclosure(self):
        data = self.submission()

        def revoke(*args, **kwargs):
            CaseMembership.objects.filter(
                case=self.case, user=self.users["editor"]
            ).delete()
            return MANIFEST, self.document.sha256

        with patch("document.manifest_views.read_source", side_effect=revoke):
            self.assertEqual(self.client.post(self.review, data).status_code, 404)
        self.assertFalse(TravelManifest.objects.exists())

    def test_large_roster_never_silently_truncates_or_accepts_guessed_links(self):
        Person.objects.bulk_create(
            Person(case=self.case, first_name=f"Fictional {i}") for i in range(100)
        )
        page = self.client.get(self.review)
        self.assertContains(page, "up to 100 people")
        self.assertNotContains(page, str(self.person.pk))
        data = decisions(page, self.person)
        self.assertEqual(self.client.post(self.review, data).status_code, 400)
        self.assertRedirects(
            self.client.post(self.review, data | {"row-2": "include"}), self.review
        )
        self.assertFalse(TravelerLink.objects.exists())

    def test_no_matches_and_changed_interpretation_never_show_a_success(self):
        unclear = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.case.owner,
            title="Uncertain dates",
            file=SimpleUploadedFile("unknown.csv", HEADER + UNCLEAR),
        )
        result = self.client.get(
            reverse("core:evidence:travel_manifest", args=[self.case.pk, unclear.pk])
        )
        self.assertContains(result, "No eligible rows")
        self.assertNotContains(result, "Publish manifest")
        self.publish()
        saved = TravelManifest.objects.get()
        with self.assertRaises(ValidationError):
            saved.save()
        saved.rows[0]["cells"][0] = "00888"
        TravelManifest.objects.filter(pk=saved.pk).update(rows=saved.rows)
        self.assertNotContains(self.client.get(self.review), "00888", status_code=409)

    def test_archive_during_review_and_retained_person_deletion(self):
        data = self.submission()

        def archive(value):
            set_evidence_archive(
                self.users["owner"],
                self.case.pk,
                "document",
                self.document.pk,
                archived=value,
            )

        archive(True)
        self.assertEqual(self.client.post(self.review, data).status_code, 404)
        archive(False)
        self.assertEqual(self.client.post(self.review, data).status_code, 409)
        self.publish()
        archive(True)
        self.login("owner")
        self.assertContains(self.client.get(self.review), "Archived")
        self.assertContains(
            self.client.get(
                reverse("people:delete", args=[self.case.pk, self.person.pk])
            ),
            self.document.title,
        )
        with self.assertRaises(RestrictedError):
            self.person.delete()
        self.document.refresh_from_db()
        plan = plan_deletion(self.document, "document")
        self.assertFalse(plan.blocker)
        ids = [entry["id"] for entry in plan.entries]
        for model in (TravelManifest, TravelerLink):
            self.assertIn(str(model.objects.get().pk), ids)
        actor = self.users["owner"]
        actor.is_superuser = True
        execute_deletion(plan, actor)
        self.assertFalse(TravelManifest.objects.exists())
        self.assertFalse(TravelerLink.objects.exists())
        self.assertTrue(Person.objects.filter(pk=self.person.pk).exists())

    def test_contradictory_retry_is_not_identical(self):
        data = self.publish()
        self.assertContains(
            self.client.post(self.review, data | {"row-3": ["hold", "include"]}),
            "already published",
            status_code=409,
        )
        self.assertEqual(TravelManifest.objects.get().rows, parse(MANIFEST))

    def test_replaced_remote_object_stops_at_its_recorded_size(self):
        storage = PrivateR2Storage(
            account_id=ACCOUNT_ID,
            bucket_name=BUCKET,
            access_key="synthetic",
            secret_key="synthetic",
        )
        remote = ObjectResponse(b"", content_length=len(MANIFEST) + 1)
        with (
            patch.object(DocumentEvidence._meta.get_field("file"), "storage", storage),
            patch("core.r2_storage._read_opener.open", return_value=remote) as request,
            patch.object(remote, "read1", wraps=remote.read1) as read,
        ):
            self.assertContains(
                self.client.get(self.review), "could not be verified", status_code=409
            )
        read.assert_not_called()
        self.assertLessEqual(request.call_args.kwargs["timeout"], 5)
        self.assertTrue(remote.closed)

    def test_no_file_read_for_ineligible_previews_or_submissions(self):
        with patch("document.manifest_views.read_source") as read:
            self.login("viewer")
            self.assertEqual(self.client.get(self.review).status_code, 404)
            self.login("editor")
            set_evidence_archive(
                self.users["owner"],
                self.case.pk,
                "document",
                self.document.pk,
                archived=True,
            )
            self.assertEqual(self.client.post(self.review).status_code, 404)
        read.assert_not_called()

    def test_reject_confirmation_before_the_source_or_linked_person_existed(self):
        later = timezone.now() + timedelta(days=1)
        data = self.submission()
        Person.objects.filter(pk=self.person.pk).update(created_at=later)
        self.assertEqual(self.client.post(self.review, data).status_code, 400)
        self.assertFalse(TravelManifest.objects.exists())
        DocumentEvidence.objects.filter(pk=self.document.pk).update(created_at=later)
        self.assertEqual(
            self.client.post(self.review, data | {"row-2": "include"}).status_code, 400
        )
        self.assertFalse(TravelManifest.objects.exists())

    def test_transfer_disallows_anachronistic_review_and_link(self):
        self.publish()
        graph, _ = capture(self.case)
        for label in ("document.documentevidence", "people.person"):
            changed = deepcopy(graph)
            changed["records"][label][0]["created_at"] = (
                timezone.now() + timedelta(days=1)
            ).isoformat()
            with self.subTest(label=label), self.assertRaises(GraphError):
                validate(changed)

    def test_multiple_choices_keep_distinct_links_and_one_document(self):
        self.publish(**{"row-3": str(self.person.pk)})
        self.assertCountEqual(
            TravelerLink.objects.filter(person=self.person).values_list(
                "source_row", flat=True
            ),
            [2, 3],
        )
        self.assertEqual(
            person_evidence(DocumentEvidence.objects.all(), self.person).get(),
            self.document,
        )

    def test_savepoint_failure_leaves_no_partial_publication(self):
        data = self.submission()
        with patch.object(
            TravelerLink, "clean", side_effect=ValidationError("No longer valid.")
        ):
            self.assertContains(
                self.client.post(self.review, data), "No longer valid.", status_code=400
            )
        self.assertFalse(TravelManifest.objects.exists())
        self.assertRedirects(self.client.post(self.review, data), self.review)

    def test_transfer_rechecks_decisions_and_original_cells_in_both_formats(self):
        self.publish()
        graph, _ = capture(self.case)
        validate_files(graph, lambda key: BytesIO(MANIFEST))
        with DiskRecords.open(1024**2) as records:
            large, _ = capture(self.case, records=records)
            validate(large)
            validate_files(large, lambda key: BytesIO(MANIFEST))
        (saved,) = graph["records"]["document.travelmanifest"]
        original = deepcopy(saved)
        for key, value in (
            ("profile", "v2"),
            ("source_sha256", "0" * 64),
            ("rows", [None]),
            ("rows", [original["rows"][2]]),
        ):
            with self.subTest(key=key), self.assertRaises(GraphError):
                saved[key] = value
                validate(graph)
            saved.update(deepcopy(original))
        saved["rows"][0]["arrival"] = "2026-07-05"
        with self.assertRaises(GraphError):
            validate(graph)
        saved.update(original)
        with self.assertRaises(GraphError):
            validate_files(
                graph, lambda key: BytesIO(MANIFEST.replace(b"Mara", b"Raya"))
            )
        (link,) = graph["records"]["document.travelerlink"]
        for invalid in (1, 4, 5, 28):
            link["source_row"] = invalid
            with self.assertRaises(GraphError):
                validate(graph)
