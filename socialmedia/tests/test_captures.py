"""Offline supplied material, independent of the Sherlock association decision."""

from hashlib import sha256
from unittest.mock import patch
from uuid import uuid4

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from cases.models import CaseMembership
from cases.transfer_graph import capture
from cases.transfer_records import GraphError
from cases.transfer_validation import validate
from core.tests.testing import EvidenceViewTestMixin
from socialmedia.models import (
    PublicCapture,
    SherlockCandidate,
    SherlockScan,
    SherlockSiteResult,
)
from text.models import TextEvidence


@override_settings(PANDECT_AIRGAP=True)
class PublicCaptureTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.login("editor")
        self.case.external_ai_enabled = False
        self.case.save(update_fields=["external_ai_enabled"])
        self.scan = SherlockScan.objects.create(
            person=self.person,
            username="cedar",
            requested_by=self.users["owner"],
            status="complete",
        )
        self.candidate = SherlockCandidate.objects.create(
            person=self.person,
            username="cedar",
            site="Example",
            profile_url="https://example.test/cedar",
        )
        self.hit = SherlockSiteResult.objects.create(
            scan=self.scan,
            site=self.candidate.site,
            candidate=self.candidate,
            status="found",
        )
        self.page = reverse(
            "socialmedia:sherlock_scan",
            args=[self.case.pk, self.person.pk, self.scan.pk],
        )
        self.history = reverse(
            "socialmedia:sherlock_history",
            args=[self.case.pk, self.person.pk, self.scan.pk, self.candidate.pk],
        )
        self.selector = (
            f"?kind=text&public_source={self.hit.pk}&results=all&scan_page=2"
        )
        self.path = self.url("create") + self.selector
        self.data = self.payload(
            "text",
            source_url=self.candidate.profile_url,
            claimed_author="River",
            published_at="2026-10-20T09:15",
            collected_at="2026-10-21T11:30",
            permission="on",
            body="  The east entrance was closed.  ",
        )

    def test_source_round_trip_archive_and_retry_without_network_or_association(self):
        with (
            patch(
                "requests.Session.send",
                side_effect=AssertionError("Unexpected request"),
            ),
            patch("socket.getaddrinfo", side_effect=AssertionError("Unexpected DNS")),
        ):
            self.assertContains(self.client.get(self.page), "Preserve public material")
            preview = self.client.get(self.path)
            self.assertEqual(
                preview.context["form"]["source_url"].value(),
                self.candidate.profile_url,
            )
            self.assertFalse(PublicCapture.objects.exists())
            response = self.client.post(self.path, self.data)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response.url,
            self.page + f"?scan_page=2&results=all#profile-{self.candidate.pk}",
        )
        saved = PublicCapture.objects.get()
        self.assertEqual(saved.hit, self.hit)
        self.assertEqual(saved.claimed_author, "River")
        self.assertLess(saved.published_at, saved.collected_at)
        self.assertEqual(saved.collected_at, saved.text.collected_at)
        self.assertEqual(saved.text.body, self.data["body"])
        self.assertEqual(
            saved.text.sha256, sha256(self.data["body"].encode()).hexdigest()
        )
        self.assertEqual(saved.text.uploaded_by, self.users["editor"])
        self.assertContains(self.client.get(self.page), "View supplied material")
        self.assertContains(
            self.client.get(self.history), self.url("detail", saved.text)
        )
        self.assertContains(
            self.client.get(self.url("detail", saved.text)),
            "Sherlock lead and review history",
        )
        self.client.post(self.url("archive", saved.text), {"confirm": "on"})
        self.assertContains(self.client.get(self.history), "Archived")
        self.assertEqual(self.client.post(self.path, self.data).status_code, 302)
        self.assertEqual(
            self.client.post(
                self.path, self.data | {"claimed_author": "New"}
            ).status_code,
            409,
        )
        self.assertEqual(TextEvidence.objects.count(), 1)
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.status, "pending")
        self.assertFalse(self.candidate.reviews.exists())
        self.assertIsNone(self.candidate.social_account_id)

    def test_return_follows_profile_after_another_review_changes_the_page(self):
        for index in range(25):
            first = SherlockCandidate.objects.create(
                person=self.person,
                site=f"Earlier {index}",
                username="cedar",
                profile_url=f"https://example.test/{index}",
                status="dismissed",
            )
            SherlockSiteResult.objects.create(
                scan=self.scan, site=first.site, status="found", candidate=first
            )
        path = self.path.replace("results=all", "result_page=1")
        self.assertContains(self.client.get(path), "Cancel")
        self.candidate.status = "dismissed"
        self.candidate.save(update_fields=["status"])
        result = self.client.post(path, self.data, follow=True)
        expected = (
            self.page
            + f"?scan_page=2&results=all&result_page=2#profile-{self.candidate.pk}"
        )
        self.assertEqual(result.redirect_chain, [(expected, 302)])
        self.assertContains(result, f'id="profile-{self.candidate.pk}"')
        self.assertContains(result, "View supplied material")
        self.assertContains(self.client.get(path), expected.replace("&", "&amp;"))

    def test_case_roles_cross_case_and_rejected_material(self):
        for changes in (
            {"source_url": ""},
            {"source_url": "https://name:password@example.test"},
            {"source_url": "ftp://example.test/file"},
            {"body": self.candidate.profile_url},
            {"collected_at": ""},
            {"permission": ""},
            {"body": ""},
        ):
            with self.subTest(changes=changes):
                self.assertEqual(
                    self.client.post(self.path, self.data | changes).status_code, 400
                )
        CaseMembership.objects.create(
            case=self.other_case, user=self.users["editor"], role="editor"
        )
        foreign = self.url("create", case=self.other_case) + self.selector
        for path in (foreign, self.path.replace(str(self.hit.pk), str(uuid4()))):
            self.assertEqual(self.client.get(path).status_code, 404)
            self.assertEqual(self.client.post(path, self.data).status_code, 404)
        self.login("viewer")
        self.assertNotContains(self.client.get(self.page), "Preserve public material")
        self.assertEqual(self.client.get(self.path).status_code, 403)
        self.assertEqual(self.client.post(self.path, self.data).status_code, 403)
        self.login("editor")
        CaseMembership.objects.filter(
            case=self.case, user=self.users["editor"]
        ).delete()
        self.assertEqual(self.client.post(self.path, self.data).status_code, 404)
        self.assertFalse(PublicCapture.objects.exists())
        self.assertFalse(TextEvidence.objects.exists())

    def test_manual_file_duplicate_review_and_atomic_recovery(self):
        manual = self.url("create") + "?kind=image&public_source=manual"
        self.assertContains(
            self.client.get(self.url("create")), "Public profile or post"
        )
        raw = b"Synthetic supplied snapshot"

        def upload(kind="image", **extra):
            return self.data | {
                "kind": kind,
                "body": "",
                "submission_id": str(uuid4()),
                "file": SimpleUploadedFile(
                    "entrance.png", raw, content_type="image/png"
                ),
                "claimed_author": "",
                "published_at": "",
                **extra,
            }

        with patch(
            "core.evidence.retention.start_added_evidence_analysis", side_effect=OSError
        ):
            self.assertEqual(self.client.post(manual, upload()).status_code, 503)
        self.assertFalse(PublicCapture.objects.exists())
        self.assertFalse(any(p.is_file() for p in self.media_root.rglob("*")))
        self.assertEqual(self.client.post(manual, upload()).status_code, 302)
        first = PublicCapture.objects.get()
        self.assertIsNone(first.hit)
        self.assertIsNone(first.published_at)
        self.assertEqual(first.image.sha256, sha256(raw).hexdigest())
        with first.image.file.open("rb") as original:
            self.assertEqual(original.read(), raw)
        response = self.client.post(self.path, upload("document"))
        self.assertContains(
            response, "Matching evidence already exists", status_code=409
        )
        self.assertEqual(PublicCapture.objects.count(), 1)
        confirm = response.context["duplicates"]["confirmation"]
        self.assertEqual(
            self.client.post(
                self.path, upload("document", duplicate_confirmation=confirm)
            ).status_code,
            302,
        )
        self.assertEqual(
            PublicCapture.objects.get(hit=self.hit).document.sha256, first.image.sha256
        )

    def test_transfer_and_delete_protect_the_exact_lead(self):
        self.client.post(self.path, self.data)
        saved = PublicCapture.objects.get()
        graph, _ = capture(self.case)
        record = graph["records"]["socialmedia.publiccapture"][0]
        self.assertEqual(record["hit_id"], str(self.hit.pk))
        for url in (
            "",
            "ftp://example.test/post",
            "https://name:secret@example.test/post",
        ):
            with self.subTest(url=url):
                record["source_url"] = url
                with self.assertRaises(GraphError):
                    validate(graph)
        record["source_url"] = saved.source_url
        record["text_id"] = None
        with self.assertRaises(GraphError):
            validate(graph)
        owner = self.users["owner"]
        owner.is_superuser = True
        owner.save(update_fields=["is_superuser"])
        self.login("owner")
        delete_person = reverse("people:delete", args=[self.case.pk, self.person.pk])
        self.assertContains(self.client.get(delete_person), "Cannot delete")
        delete = self.url("delete", saved.text)
        review = self.client.get(delete)
        self.assertContains(review, "Public capture")
        self.assertEqual(
            self.client.post(
                delete,
                {"confirm": "on", "revision": review.context["deletion_revision"]},
            ).status_code,
            302,
        )
        self.assertFalse(PublicCapture.objects.exists())
        self.assertNotContains(self.client.get(delete_person), "Cannot delete")
