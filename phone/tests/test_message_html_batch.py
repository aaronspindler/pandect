"""Shared-folder review and recovery through the normal HTML import endpoints."""

from io import BytesIO
from uuid import uuid4

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from PIL import Image

from cases.models import CaseMembership
from core.analysis.worker import process_run
from core.models import AnalysisRun
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from phone.imessage_html_batch import MAX_HTML_BATCH_CONVERSATIONS
from phone.tests.test_message_html_parser import message_html_fixture, part


class MessageHTMLBatchTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.login("editor")
        self.submission_id = uuid4()
        self.upload_url = reverse("phone:imessage_html_upload", args=[self.case.pk])

    def queue(self, index, name, *, path=None):
        path = path or f"{name}/photo.png"
        html = message_html_fixture(
            part(f'<div class="attachment"><img src="attachments/{path}"></div>')
        )
        return self.client.post(
            self.upload_url,
            {
                "submission_id": self.submission_id,
                "batch_index": index,
                "timezone": "UTC",
                "confirm_timezone": "on",
                "file": SimpleUploadedFile(f"{name}.html", html.encode()),
            },
            headers={"accept": "application/json"},
        )

    def test_batch_replays_each_position_and_recovers_paths_and_publication(self):
        first = self.queue(0, "first").json()
        second = self.queue(1, "second").json()
        self.assertEqual(first, self.queue(0, "first").json())
        self.assertEqual(self.queue(0, "changed").status_code, 409)
        self.assertEqual(
            self.queue(MAX_HTML_BATCH_CONVERSATIONS, "large").status_code, 409
        )
        self.assertEqual(DocumentEvidence.objects.count(), 2)
        self.assertEqual(AnalysisRun.objects.count(), 2)
        self.assertEqual(first["batch_url"], second["batch_url"])
        response = self.client.get(first["batch_url"])
        self.assertTrue(response.context["batch_pending"])
        self.assertEqual(
            [(row["name"], row["status"]) for row in response.context["batch_reviews"]],
            [("first.html", "preparing"), ("second.html", "preparing")],
        )
        self.assertEqual(
            self.client.get(first["manifest_url"]).json()["status"], "preparing"
        )

        for run in AnalysisRun.objects.all():
            process_run(run.pk)
        response = self.client.get(first["batch_url"])
        self.assertFalse(response.context["batch_pending"])
        self.assertEqual(
            [row["status"] for row in response.context["batch_reviews"]],
            ["ready", "ready"],
        )
        first_manifest = self.client.get(first["manifest_url"]).json()
        second_manifest = self.client.get(second["manifest_url"]).json()
        self.assertEqual(first_manifest["paths"], ["first/photo.png"])
        self.assertEqual(second_manifest["paths"], ["second/photo.png"])
        with BytesIO() as payload:
            Image.new("RGB", (1, 1), "green").save(payload, "PNG")
            upload = SimpleUploadedFile("photo.png", payload.getvalue())
        response = self.client.post(
            first_manifest["upload_url"],
            {"path": "first/photo.png", "file": upload},
            headers={"accept": "application/json"},
        )
        self.assertEqual(response.status_code, 200, response.content)
        resumed = self.client.get(first["manifest_url"]).json()
        self.assertEqual(resumed["supplied"], ["first/photo.png"])
        self.assertNotEqual(resumed["manifest"], first_manifest["manifest"])
        self.assertEqual(self.client.get(second["manifest_url"]).json()["supplied"], [])

        response = self.client.post(
            first["review_url"],
            {
                "attachment_manifest_sha256": resumed["manifest"],
                "account-person": "create",
                "account-first_name": "Export account",
                "correspondent-person": "create",
                "correspondent-first_name": "Correspondent",
                "direct_chat": "on",
                "confirm": "on",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            self.client.get(first["manifest_url"]).json()["status"], "importing"
        )
        final = AnalysisRun.objects.get(parameters__phase="import")
        self.assertIs(final.parameters["html_media"], True)
        process_run(final.pk)
        self.assertEqual(
            self.client.get(first["manifest_url"]).json()["status"], "imported"
        )
        self.assertEqual(
            self.client.get(first["review_url"]).context["html_batch_url"],
            first["batch_url"],
        )

    def test_batch_and_individual_review_keep_the_conversations_origin(self):
        self.upload_url += "?from=conversations&list_page=4"
        first = self.queue(0, "first").json()
        batch = self.client.get(first["batch_url"])
        self.assertEqual(
            batch.context["back_url"],
            reverse("phone:conversation_list", args=[self.case.pk], query={"page": 4}),
        )
        review = self.client.get(batch.context["batch_reviews"][0]["review_url"])
        self.assertEqual(review.context["html_batch_url"], first["batch_url"])

    def test_batch_token_and_manifests_recheck_case_access(self):
        result = self.queue(0, "first").json()
        process_run(AnalysisRun.objects.get().pk)
        batch_url, manifest_url = result["batch_url"], result["manifest_url"]
        CaseMembership.objects.create(
            case=self.other_case, user=self.users["editor"], role="editor"
        )
        for url in (batch_url, manifest_url):
            self.assertEqual(
                self.client.get(
                    url.replace(str(self.case.pk), str(self.other_case.pk))
                ).status_code,
                404,
            )
        self.assertEqual(self.client.get(batch_url[:-1] + "x/").status_code, 404)

        self.login("viewer")
        self.assertFalse(self.client.get(batch_url).context["can_edit"])
        manifest = self.client.get(manifest_url).json()
        self.assertEqual(manifest["status"], "ready")
        self.assertEqual(manifest["paths"], [])
        self.assertEqual(manifest["upload_url"], "")
        self.assertEqual(self.queue(1, "forbidden").status_code, 403)

        self.login("editor")
        CaseMembership.objects.filter(
            case=self.case, user=self.users["editor"]
        ).delete()
        for url in (batch_url, manifest_url):
            self.assertEqual(self.client.get(url).status_code, 404)
