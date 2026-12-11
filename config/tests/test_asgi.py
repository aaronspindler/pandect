"""Exercise the deployed ASGI callable, including the order of body receipt."""

import asyncio
import json
import logging
import os
from datetime import timedelta
from hashlib import sha256
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode
from uuid import uuid4

from allauth.account.models import EmailAddress
from asgiref.sync import async_to_sync, sync_to_async
from asgiref.testing import ApplicationCommunicator
from django.conf import settings
from django.contrib.auth.models import Permission
from django.core import signing
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TransactionTestCase, override_settings
from django.test.client import BOUNDARY, MULTIPART_CONTENT, encode_multipart
from django.urls import reverse
from django.utils import timezone

from cases.models import CaseMembership
from cases.transfer_models import CaseTransfer
from cases.transfer_storage import workspace
from config.access import FORM_BODY_LIMIT
from config.asgi import application
from config.http_body import PandectASGIHandler, RequestBody
from config.request_capacity import RequestCapacity
from core.evidence.uploads import TRANSFER_MULTIPART_OVERHEAD
from core.evidence_chat.hosted_agent import MAX_BODY, SALT
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from phone.models import InstagramReview
from request_activity import bodies
from request_activity.capture import RequestCapture


class UnifiedASGITests(EvidenceViewTestMixin, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.setUpTestData()
        self.upload = reverse("core:evidence:create", args=[self.case.pk])

    def request(
        self,
        path,
        *,
        role=None,
        chunks=(),
        headers=(),
        method="POST",
        content_type=MULTIPART_CONTENT,
        disconnect=False,
        source="192.0.2.10",
    ):
        cookies = {settings.CSRF_COOKIE_NAME: "a" * 32}
        if role:
            self.login(role)
            cookies[settings.SESSION_COOKIE_NAME] = self.client.session.session_key
        scope = {
            "type": "http",
            "path": path,
            "method": method,
            "client": (source, 1234),
            "headers": [
                (b"host", b"testserver"),
                (b"content-type", content_type.encode()),
                (b"accept", b"application/json"),
                (
                    b"cookie",
                    "; ".join(
                        f"{key}={value}" for key, value in cookies.items()
                    ).encode(),
                ),
                *headers,
            ],
        }

        async def exchange():
            received, sent = [], []
            remaining = iter(chunks)
            ended = False

            async def receive():
                nonlocal ended
                if ended:
                    await asyncio.Future()
                chunk = next(remaining, None)
                if chunk is not None:
                    received.append(len(chunk))
                    return {"type": "http.request", "body": chunk, "more_body": True}
                if disconnect:
                    return {"type": "http.disconnect"}
                if not received:
                    self.fail("The rejected request consumed its body.")
                ended = True
                return {"type": "http.request", "body": b""}

            async def send(message):
                sent.append(message)

            async with asyncio.timeout(5):
                await application(scope, receive, send)
            return sent, received

        return async_to_sync(exchange)()

    def enable_audit(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(
            patch.dict(os.environ, {"PANDECT_REQUEST_ACTIVITY_BODY_DIR": directory})
        )
        capture = RequestCapture(
            trusted_proxies=(),
            key=b"test-key" * 4,
            version=1,
            logger=logging.getLogger("pandect.testing"),
        )
        events = []
        self.enterContext(patch.object(capture, "begin", AsyncMock()))
        self.enterContext(
            patch.object(
                capture,
                "enqueue",
                side_effect=lambda event: events.append(event) or True,
            )
        )
        self.enterContext(patch.object(application, "capture", capture))
        self.enterContext(patch.object(application, "started", True))
        return events

    def test_audit_observes_only_admitted_bytes_and_the_authenticated_actor(self):
        events = self.enable_audit()
        self.assertEqual(self.request(self.upload)[0][0]["status"], 401)
        original = b"synthetic evidence body"
        csrf = "a" * 32
        payload = encode_multipart(
            BOUNDARY,
            {
                "kind": "document",
                "title": "Synthetic audit",
                "submission_id": str(uuid4()),
                "csrfmiddlewaretoken": csrf,
                "file": SimpleUploadedFile("original.txt", original),
            },
        )
        response, _ = self.request(
            self.upload, role="editor", chunks=[payload[:50], payload[50:]]
        )
        self.assertEqual(response[0]["status"], 201)
        self.assertTrue(bodies.drain_body_writers())
        rejected, accepted = events
        self.assertEqual(rejected["details"]["body"]["state"], "unread")
        self.assertEqual(rejected["details"]["authentication"], "anonymous")
        self.assertIsNone(rejected["account_id"])
        self.assertEqual(accepted["account_id"], str(self.users["editor"].pk))
        self.assertEqual(accepted["details"]["path"], self.upload)
        self.assertEqual(accepted["details"]["body"]["state"], "complete")
        self.assertEqual(accepted["details"]["body"]["observed_bytes"], len(payload))
        with bodies.open_body(accepted["event_id"]) as stream:
            captured = stream.read()
        self.assertIn(original, captured)
        self.assertNotIn(csrf.encode(), captured)
        self.assertEqual(
            DocumentEvidence.objects.get().sha256, sha256(original).hexdigest()
        )
        self.request(
            reverse("account_timezone"),
            role="editor",
            chunks=[b""],
            headers=[(b"x-csrftoken", csrf.encode())],
            content_type="application/x-www-form-urlencoded",
        )
        empty = events[-1]
        self.assertEqual(empty["details"]["body"]["state"], "empty")
        self.assertEqual(empty["details"]["body"]["observed_bytes"], 0)

    def test_audit_keeps_an_open_stream_separate_from_concurrent_requests(self):
        events = self.enable_audit()
        self.login("viewer")
        cookie = self.client.session.session_key
        scope = {
            "type": "http",
            "method": "GET",
            "path": reverse("case_events", args=[self.case.pk]),
            "headers": [
                (b"host", b"testserver"),
                (b"cookie", f"{settings.SESSION_COOKIE_NAME}={cookie}".encode()),
            ],
        }

        async def run():
            stream = ApplicationCommunicator(application, scope)
            self.assertEqual((await stream.receive_output())["status"], 200)
            self.assertIn(b": connected", (await stream.receive_output())["body"])
            self.assertEqual(events, [])
            anonymous = ApplicationCommunicator(
                application, {**scope, "headers": [(b"host", b"testserver")]}
            )
            self.assertEqual((await anonymous.receive_output())["status"], 404)
            await anonymous.wait()
            self.assertEqual(len(events), 1)
            await stream.send_input({"type": "http.disconnect"})
            await stream.wait()

        with patch("config.asgi.case_events.listening", True):
            async_to_sync(run)()
        anonymous, event = events
        self.assertEqual(anonymous["details"]["authentication"], "anonymous")
        self.assertIsNone(anonymous["account_id"])
        self.assertNotEqual(anonymous["event_id"], event["event_id"])
        self.assertEqual(event["account_id"], str(self.users["viewer"].pk))
        self.assertEqual(event["details"]["route_name"], "case_events")
        self.assertEqual(event["details"]["body"]["state"], "unread")
        self.assertEqual(event["details"]["outcome"], "interrupted")

    def test_account_case_and_unknown_route_rejected_without_receiving_body(self):
        for role, status in ((None, 401), ("viewer", 403), ("outsider", 404)):
            with self.subTest(role=role):
                sent, received = self.request(self.upload, role=role)
                self.assertEqual(sent[0]["status"], status)
                self.assertFalse(received)
                self.assertIn(
                    b"no-store",
                    dict((k.lower(), v) for k, v in sent[0]["headers"])[
                        b"cache-control"
                    ],
                )
        EmailAddress.objects.filter(user=self.users["owner"]).update(verified=False)
        self.assertEqual(self.request(self.upload, role="owner")[0][0]["status"], 403)
        CaseMembership.objects.filter(user=self.users["editor"]).delete()
        self.assertEqual(self.request(self.upload, role="editor")[0][0]["status"], 404)
        self.assertEqual(self.request("/missing/")[0][0]["status"], 404)

    def test_public_body_policies_apply_before_receiving_input(self):
        url = reverse("health")
        for method, status in (("GET", 200), ("POST", 405)):
            with self.subTest(method=method):
                sent, received = self.request(url, method=method)
                self.assertEqual(sent[0]["status"], status)
                self.assertFalse(received)
        sent, received = self.request(
            reverse("account_login"),
            content_type="application/x-www-form-urlencoded",
            headers=[(b"content-length", str(FORM_BODY_LIMIT + 1).encode())],
        )
        self.assertEqual(sent[0]["status"], 413)
        self.assertFalse(received)

    def test_instagram_upload_rejects_other_investigators_and_expiry_before_body(self):
        draft = InstagramReview.objects.create(
            case=self.case,
            requested_by=self.users["owner"],
            expires_at=timezone.now() + timedelta(hours=1),
        )
        expired = InstagramReview.objects.create(
            case=self.case,
            requested_by=self.users["owner"],
            expires_at=timezone.now() - timedelta(seconds=1),
        )
        for kind in ("source", "media"):
            with self.subTest(kind=kind):
                current_route = reverse(
                    f"phone:instagram_upload_{kind}", args=[self.case.pk, draft.pk]
                )
                sent, received = self.request(current_route, role="editor")
                self.assertEqual(sent[0]["status"], 404)
                self.assertFalse(received)
                expired_route = reverse(
                    f"phone:instagram_upload_{kind}", args=[self.case.pk, expired.pk]
                )
                sent, received = self.request(expired_route, role="owner")
                self.assertEqual(sent[0]["status"], 409)
                self.assertFalse(received)

    @override_settings(PANDECT_CASE_TRANSFER_MAX_BYTES=4096)
    def test_case_transfer_upload_checks_attempt_before_reading_body(self):
        job = CaseTransfer.objects.create(
            actor=self.users["owner"],
            direction=CaseTransfer.Direction.IMPORT,
            status=CaseTransfer.Status.AWAITING_UPLOAD,
            expires_at=timezone.now() + timedelta(hours=1),
            reservation=16_384,
        )
        route = reverse("cases:transfer_upload", args=[job.pk])
        with patch("cases.transfer.enabled", return_value=True):
            response, read = self.request(route)
            self.assertEqual(response[0]["status"], 401)
            self.assertFalse(read)
            response, read = self.request(route, role="outsider")
            self.assertEqual(response[0]["status"], 404)
            self.assertFalse(read)
            body_limit = (
                settings.PANDECT_CASE_TRANSFER_MAX_BYTES + TRANSFER_MULTIPART_OVERHEAD
            )
            response, read = self.request(
                route,
                role="owner",
                headers=[(b"content-length", str(body_limit + 1).encode())],
            )
            self.assertEqual(response[0]["status"], 413)
            self.assertFalse(read)

    @override_settings(PANDECT_CASE_TRANSFER_MAX_BYTES=8192)
    def test_case_transfer_upload_releases_failed_csrf_claim_and_can_retry(self):
        job = CaseTransfer.objects.create(
            actor=self.users["owner"],
            direction=CaseTransfer.Direction.IMPORT,
            status=CaseTransfer.Status.AWAITING_UPLOAD,
            expires_at=timezone.now() + timedelta(hours=1),
            reservation=16_384,
        )
        route = reverse("cases:transfer_upload", args=[job.pk])
        content = b"Synthetic package payload for transport"
        with patch("cases.transfer.enabled", return_value=True):
            payload = encode_multipart(
                BOUNDARY, {"package": SimpleUploadedFile("case.pandect", content)}
            )
            response, read = self.request(route, role="owner", chunks=(payload,))
            self.assertEqual(response[0]["status"], 403)
            self.assertEqual(read, [len(payload)])
            job.refresh_from_db()
            self.assertIsNone(job.upload_token)
            self.assertIsNone(job.input_generation)
            self.assertFalse(workspace(job.pk).exists())

            payload = encode_multipart(
                BOUNDARY,
                {
                    "csrfmiddlewaretoken": "a" * 32,
                    "package": SimpleUploadedFile("case.pandect", content),
                },
            )
            response, read = self.request(route, role="owner", chunks=(payload,))
            self.assertEqual(response[0]["status"], 302)
            self.assertEqual(read, [len(payload)])
        job.refresh_from_db()
        self.assertEqual(job.status, CaseTransfer.Status.AWAITING_CODE)
        self.assertIsNone(job.upload_token)
        self.assertIsNotNone(job.input_generation)
        self.assertEqual(
            (workspace(job.pk, job.input_generation) / "encrypted").read_bytes(),
            content,
        )

    @override_settings(PANDECT_CASE_TRANSFER_MAX_BYTES=4096)
    def test_transfer_chunk_rejects_unavailable_requests_before_reading_body(self):
        job = CaseTransfer.objects.create(
            actor=self.users["owner"],
            direction=CaseTransfer.Direction.IMPORT,
            status=CaseTransfer.Status.AWAITING_UPLOAD,
            expires_at=timezone.now() + timedelta(hours=1),
            reservation=16_384,
        )
        route = reverse("cases:transfer_upload_chunk", args=[job.pk])
        identity = [(b"x-pandect-upload-id", str(uuid4()).encode())]
        size = (b"x-pandect-upload-size", b"32")
        offset = (b"x-pandect-upload-offset", b"0")
        with (
            patch("cases.transfer.enabled", return_value=True),
            patch("core.evidence.uploads.TRANSFER_CHUNK_BYTES", 16),
        ):
            for role, headers, status in (
                (None, [*identity, size, offset], 401),
                ("outsider", [*identity, size, offset], 404),
                ("owner", [], 400),
                ("owner", [*identity, size, (offset[0], b"1")], 409),
                ("owner", [*identity, (size[0], b"4097"), offset], 409),
                (
                    "owner",
                    [
                        *identity,
                        size,
                        offset,
                        (
                            b"content-length",
                            str(17 + TRANSFER_MULTIPART_OVERHEAD).encode(),
                        ),
                    ],
                    413,
                ),
            ):
                with self.subTest(role=role, status=status):
                    sent, received = self.request(route, role=role, headers=headers)
                    self.assertEqual(sent[0]["status"], status)
                    self.assertFalse(received)
        job.refresh_from_db()
        self.assertIsNone(job.upload_token)
        self.assertIsNone(job.input_generation)
        self.assertFalse(workspace(job.pk).exists())

    @override_settings(PANDECT_CASE_TRANSFER_MAX_BYTES=4096)
    def test_transfer_chunk_checks_csrf_and_reports_durable_offset(self):
        job = CaseTransfer.objects.create(
            actor=self.users["owner"],
            direction=CaseTransfer.Direction.IMPORT,
            status=CaseTransfer.Status.AWAITING_UPLOAD,
            expires_at=timezone.now() + timedelta(hours=1),
            reservation=16_384,
        )
        route = reverse("cases:transfer_upload_chunk", args=[job.pk])
        upload_id = uuid4()
        headers = [
            (b"x-pandect-upload-id", str(upload_id).encode()),
            (b"x-pandect-upload-size", b"10"),
        ]
        first = [*headers, (b"x-pandect-upload-offset", b"0")]

        def post(data, headers, *, csrf=True):
            payload = encode_multipart(
                BOUNDARY, {"package": SimpleUploadedFile("case.pandect", data)}
            )
            if csrf:
                headers = [*headers, (b"x-csrftoken", b"a" * 32)]
            return self.request(
                route, role="owner", headers=headers, chunks=(payload,)
            )[0]

        with (
            patch("cases.transfer.enabled", return_value=True),
            patch("core.evidence.uploads.TRANSFER_CHUNK_BYTES", 6),
        ):
            sent = post(b"123456", first, csrf=False)
            self.assertEqual(sent[0]["status"], 403)
            job.refresh_from_db()
            self.assertIsNone(job.upload_token)
            self.assertIsNone(job.input_generation)

            sent = post(b"1234567", first)
            self.assertEqual(sent[0]["status"], 413)
            job.refresh_from_db()
            self.assertIsNone(job.upload_token)
            self.assertIsNone(job.input_generation)

            sent = post(b"123456", first)
            self.assertEqual(sent[0]["status"], 200)
            response_headers = {
                name.lower(): value for name, value in sent[0]["headers"]
            }
            self.assertIn(b"no-store", response_headers[b"cache-control"])
            self.assertTrue(response_headers[b"x-pandect-session"])
            self.assertEqual(
                json.loads(sent[1]["body"]),
                {
                    "received": 6,
                    "complete": False,
                    "next": None,
                },
            )
            job.refresh_from_db()
            self.assertEqual(job.input_generation, upload_id)
            self.assertEqual(job.status, CaseTransfer.Status.AWAITING_UPLOAD)
            sent, received = self.request(
                route,
                role="owner",
                headers=[*headers, (b"x-pandect-upload-offset", b"1")],
            )
            self.assertEqual(sent[0]["status"], 409)
            self.assertFalse(received)
            sent, received = self.request(
                route,
                role="owner",
                method="GET",
                headers=[(headers[0][0], str(uuid4()).encode()), headers[1]],
            )
            self.assertEqual(sent[0]["status"], 409)
            self.assertFalse(received)

            sent = post(b"78901", [*headers, (b"x-pandect-upload-offset", b"6")])
            self.assertEqual(sent[0]["status"], 413)
            job.refresh_from_db()
            self.assertEqual(job.bytes, 6)

            sent = post(b"7890", [*headers, (b"x-pandect-upload-offset", b"6")])
            self.assertEqual(sent[0]["status"], 200)
            sent, received = self.request(
                route, role="owner", headers=headers, method="GET"
            )
            self.assertEqual(sent[0]["status"], 200)
            self.assertFalse(received)
            self.assertEqual(
                json.loads(sent[1]["body"]),
                {
                    "received": 10,
                    "complete": True,
                    "next": reverse("cases:transfer_status", args=[job.pk]),
                },
            )
        job.refresh_from_db()
        self.assertEqual(job.status, CaseTransfer.Status.AWAITING_CODE)
        self.assertIsNone(job.upload_token)
        self.assertEqual(
            (workspace(job.pk, upload_id) / "encrypted").read_bytes(), b"1234567890"
        )

    def test_callback_authentication_and_route_limit_apply_before_receiving_input(self):
        turn_id = uuid4()
        url = reverse("core:chat:agent_callback", args=[self.case.pk, turn_id])
        sent, received = self.request(url, content_type="application/json")
        self.assertEqual(sent[0]["status"], 403)
        self.assertFalse(received)

        token = signing.dumps(
            [str(self.case.pk), str(turn_id), str(uuid4()), 1], salt=SALT
        )
        sent, received = self.request(
            url,
            content_type="application/json",
            headers=[
                (b"authorization", f"Bearer {token}".encode()),
                (b"content-length", str(MAX_BODY + 1).encode()),
            ],
        )
        self.assertEqual(sent[0]["status"], 413)
        self.assertFalse(received)

    def test_large_message_review_form_requires_case_edit_access(self):
        url = reverse("phone:imessage_review", args=[self.case.pk, uuid4()])
        fields = {"csrfmiddlewaretoken": "a" * 32}
        for index in range(100):
            for field in ("first_name", "last_name"):
                fields[f"sender_{index}_{field}"] = "名" * 150
        payload = urlencode(fields).encode()
        self.assertGreater(len(payload), FORM_BODY_LIMIT)
        content_type = "application/x-www-form-urlencoded"

        sent, received = self.request(url, role="viewer", content_type=content_type)
        self.assertEqual(sent[0]["status"], 403)
        self.assertFalse(received)

        sent, received = self.request(
            url, role="editor", content_type=content_type, chunks=[payload]
        )
        self.assertEqual(sent[0]["status"], 404)  # No import with the requested ID.
        self.assertEqual(received, [len(payload)])

    def test_public_body_capacity_keeps_private_form_capacity_available(self):
        with patch("config.http_body.PUBLIC_BODY_SLOTS", RequestCapacity(0, source=2)):
            sent, received = self.request(reverse("account_login"))
            self.assertEqual(sent[0]["status"], 503)
            self.assertFalse(received)

            fields = {
                "kind": "text",
                "title": "Synthetic note",
                "body": "Ordinary inline evidence",
                "csrfmiddlewaretoken": "a" * 32,
                "submission_id": str(uuid4()),
            }
            sent, _ = self.request(
                self.upload, role="editor", chunks=[encode_multipart(BOUNDARY, fields)]
            )
            self.assertEqual(sent[0]["status"], 201)

    @override_settings(ALLAUTH_TRUSTED_PROXY_COUNT=0)
    def test_public_capacity_uses_the_connected_source_without_trusted_proxies(self):
        slots = RequestCapacity(4, source=1)
        self.assertIsNone(slots.acquire(source="192.0.2.10"))
        url = reverse("account_login")
        with patch("config.http_body.PUBLIC_BODY_SLOTS", slots):
            sent, received = self.request(
                url, headers=[(b"x-forwarded-for", b"192.0.2.30")]
            )
            self.assertEqual(sent[0]["status"], 429)
            self.assertFalse(received)
            data = b"csrfmiddlewaretoken=" + b"a" * 32
            sent, received = self.request(
                url,
                chunks=[data],
                content_type="application/x-www-form-urlencoded",
                source="192.0.2.20",
            )
            self.assertEqual(sent[0]["status"], 400)  # Empty credentials reach allauth.
            self.assertEqual(received, [len(data)])
        slots.release(source="192.0.2.10")

    def test_ordinary_cross_case_form_is_rejected_before_body_receipt(self):
        url = reverse("cases:case_settings", args=[self.case.pk])
        sent, received = self.request(
            url, role="outsider", content_type="application/x-www-form-urlencoded"
        )
        self.assertEqual(sent[0]["status"], 404)
        self.assertFalse(received)

    def test_pending_case_allows_only_the_owner_to_retry_deletion(self):
        previous = timezone.now() - timedelta(hours=1)
        self.case.deletion_requested_at = previous
        self.case.save(update_fields=["deletion_requested_at"])
        retry = reverse("cases:case_delete", args=[self.case.pk])
        settings_url = reverse("cases:case_settings", args=[self.case.pk])
        for url, role in (
            (retry, "editor"),
            (retry, "outsider"),
            (settings_url, "owner"),
        ):
            sent, received = self.request(url, role=role)
            self.assertEqual(sent[0]["status"], 404)
            self.assertFalse(received)

        self.login("owner")
        review = self.client.get(retry)
        data = urlencode(
            {
                "confirm": "on",
                "revision": review.context["revision"],
                "csrfmiddlewaretoken": "a" * 32,
            }
        ).encode()
        sent, received = self.request(
            retry,
            role="owner",
            chunks=[data],
            content_type="application/x-www-form-urlencoded",
        )
        self.assertEqual(received, [len(data)])
        self.assertEqual(sent[0]["status"], 302)
        self.case.refresh_from_db()
        self.assertGreater(self.case.deletion_requested_at, previous)

    async def test_idle_body_deadline_does_not_extend_for_empty_chunks(self):
        async def stalled_receive():
            await asyncio.sleep(0.01)
            return {"type": "http.request", "body": b"", "more_body": True}

        body = RequestBody(stalled_receive)
        self.addCleanup(body.file.close)
        with self.assertRaises(TimeoutError):
            await body.load(100, allow_files=False, idle_seconds=0.05)

    @override_settings(DATA_UPLOAD_MAX_MEMORY_SIZE=4096, FILE_UPLOAD_MAX_MEMORY_SIZE=64)
    def test_only_permitted_admin_original_additions_accept_large_bodies(self):
        for role in ("owner", "editor", "viewer"):
            self.users[role].is_staff = True
            self.users[role].save(update_fields=["is_staff"])
        add_document = Permission.objects.get(
            content_type__app_label="document", codename="add_documentevidence"
        )
        self.users["editor"].user_permissions.add(add_document)
        self.users["viewer"].user_permissions.add(add_document)
        add = reverse("admin:document_documentevidence_add")
        for role in ("owner", "viewer"):
            # The owner lacks model permission and the viewer has no editable case.
            sent, _ = self.request(add, role=role)
            self.assertEqual(sent[0]["status"], 403)

        for path in (
            reverse("admin:index"),
            reverse("admin:document_documentevidence_changelist"),
            reverse("admin:document_documentevidence_change", args=[uuid4()]),
        ):
            sent, _ = self.request(
                path, role="editor", headers=[(b"content-length", b"4097")]
            )
            self.assertEqual(sent[0]["status"], 413)
        csrf = {"csrfmiddlewaretoken": "a" * 32}
        sent, _ = self.request(
            reverse("admin:index"),
            role="editor",
            chunks=[encode_multipart(BOUNDARY, csrf)],
        )
        self.assertEqual(sent[0]["status"], 200)

        for case, status in ((self.other_case, 200), (self.case, 302)):
            encoded = encode_multipart(
                BOUNDARY,
                {
                    **csrf,
                    "case": case.pk,
                    "title": "Admin original",
                    "_save": "Save",
                    "file": SimpleUploadedFile("source.txt", b"x" * 8192),
                },
            )
            sent, _ = self.request(add, role="editor", chunks=[encoded])
            self.assertEqual(sent[0]["status"], status)
            self.assertFalse(
                DocumentEvidence.objects.filter(case=self.other_case).exists()
            )
        self.assertEqual(DocumentEvidence.objects.get().case_id, self.case.pk)

    @override_settings(
        PANDECT_MAX_FILE_BYTES=1024,
        DATA_UPLOAD_MAX_MEMORY_SIZE=512,
        FILE_UPLOAD_MAX_MEMORY_SIZE=8,
    )
    def test_declared_chunked_and_interrupted_bodies_are_bounded(self):
        events = self.enable_audit()
        sent, _ = self.request(
            self.upload, role="owner", headers=[(b"content-length", b"1537")]
        )
        self.assertEqual(sent[0]["status"], 413)
        rejected = events.pop()
        self.assertEqual(rejected["details"]["body"]["state"], "unread")
        writes = []
        original = RequestBody.write_to_disk

        def track_write(body, chunk):
            writes.append(len(chunk))
            return original(body, chunk)

        with patch.object(RequestBody, "write_to_disk", track_write):
            sent, received = self.request(
                self.upload, role="editor", chunks=[b"x" * 512] * 5
            )
        self.assertEqual(sent[0]["status"], 413)
        self.assertEqual(received, [512] * 4)
        self.assertEqual(writes, [512] * 3)
        self.assertTrue(bodies.drain_body_writers())
        oversize = events.pop()
        self.assertEqual(oversize["details"]["body"]["observed_bytes"], sum(writes))
        for method, content_type in (
            ("PUT", "multipart/form-data"),
            ("POST", "text/plain"),
        ):
            with self.subTest(method=method):
                sent, _ = self.request(
                    self.upload,
                    role="editor",
                    method=method,
                    content_type=content_type,
                    headers=[(b"content-length", b"513")],
                )
                self.assertEqual(sent[0]["status"], 413)
        sent, _ = self.request(
            self.upload, role="owner", chunks=[b"x" * 32], disconnect=True
        )
        self.assertEqual(sent[0]["status"], 400)
        self.assertFalse(DocumentEvidence.objects.exists())

    @override_settings(FILE_UPLOAD_MAX_MEMORY_SIZE=8192)
    def test_chunked_authorized_file_keeps_original_bytes_and_csrf(self):
        original = b"preserved original\r\n" * 7000
        for csrf, status in ((False, 403), (True, 201)):
            fields = {
                "kind": "document",
                "title": "Synthetic",
                "submission_id": str(uuid4()),
                "file": SimpleUploadedFile("source.txt", original),
            }
            if csrf:
                fields["csrfmiddlewaretoken"] = "a" * 32
            encoded = encode_multipart(BOUNDARY, fields)
            sent, _ = self.request(
                self.upload,
                role="editor",
                chunks=[encoded[i : i + 8192] for i in range(0, len(encoded), 8192)],
            )
            self.assertEqual(sent[0]["status"], status)
        response = json.loads(sent[1]["body"])
        item = DocumentEvidence.objects.get(pk=response["id"])
        self.assertEqual(item.sha256, sha256(original).hexdigest())

    @override_settings(
        PANDECT_MAX_FILE_BYTES=1024,
        PANDECT_MAX_SCREENSHOT_BATCH_BYTES=1600,
        DATA_UPLOAD_MAX_MEMORY_SIZE=512,
    )
    def test_screenshot_route_uses_its_own_aggregate_body_budget(self):
        url = reverse("phone:screenshot_upload", args=[self.case.pk])

        def multipart(size):
            return encode_multipart(
                BOUNDARY,
                {
                    "csrfmiddlewaretoken": "a" * 32,
                    "submission_id": str(uuid4()),
                    "app": "whatsapp",
                    "files": [
                        SimpleUploadedFile(f"capture-{index}.png", b"x" * size)
                        for index in range(2)
                    ],
                },
            )

        encoded = multipart(700)
        self.assertGreater(len(encoded), 1024 + 512)
        with patch("phone.screenshot_views.start_import") as start:
            start.return_value = SimpleNamespace(pk=uuid4())
            sent, received = self.request(url, role="editor", chunks=[encoded])
            self.assertEqual(received, [len(encoded)])
            self.assertEqual(sent[0]["status"], 302)
            self.assertEqual(
                [file.size for file in start.call_args.args[2]], [700, 700]
            )
        oversized = multipart(900)
        self.assertGreater(len(oversized), 1600 + 512)
        sent, received = self.request(
            url,
            role="editor",
            headers=[(b"content-length", str(len(oversized)).encode())],
        )
        self.assertEqual(sent[0]["status"], 413)
        self.assertFalse(received)

    async def test_static_response_stops_on_disconnect_before_or_during_send(self):
        events = self.enable_audit()
        asset = self.media_root / "large.css"
        asset.write_bytes(b"x" * 256 * 1024)
        scope = {
            "type": "http",
            "path": "/static/large.css",
            "method": "GET",
            "headers": [(b"host", b"testserver")],
        }
        with self.settings(STATIC_ROOT=self.media_root):
            handler = PandectASGIHandler()

        async def interrupted(at_headers):
            incoming = asyncio.Queue()
            await incoming.put({"type": "http.request", "body": b""})
            delivered = []

            async def send(message):
                if message["type"] == "http.response.start":
                    self.assertEqual(message["status"], 200)
                else:
                    delivered.append(len(message.get("body", b"")))
                if delivered or at_headers:
                    await incoming.put({"type": "http.disconnect"})
                    # Gunicorn HTTP/1 may have a write waiting for capacity.
                    # Django's disconnect watcher must cancel this await.
                    await asyncio.Future()

            with patch("config.asgi.http_application", handler):
                async with asyncio.timeout(2):
                    await application(scope, incoming.get, send)
            self.assertEqual(delivered, [] if at_headers else [handler.chunk_size])
            event = events.pop()
            self.assertEqual(event["details"]["path"], "/static/large.css")
            self.assertEqual(event["details"]["outcome"], "interrupted")
            self.assertEqual(event["details"]["authentication"], "unknown")

        for at_headers in (True, False):
            with self.subTest(at_headers=at_headers):
                await interrupted(at_headers)

    async def test_http_and_event_readiness_share_one_application(self):
        @sync_to_async
        def editor_cookie():
            self.login("editor")
            session_key = self.client.session.session_key
            return f"{settings.SESSION_COOKIE_NAME}={session_key}".encode()

        # Hold the upload in receive() while the same worker serves the
        # listener's readiness and an ordinary Django health request.
        upload_waiting = asyncio.Event()

        async def delayed(scope, receive, send):
            async def wait_for_body():
                upload_waiting.set()
                return await receive()

            await application(scope, wait_for_body, send)

        stalled = ApplicationCommunicator(
            delayed,
            {
                "type": "http",
                "method": "POST",
                "path": self.upload,
                "headers": [
                    (b"host", b"testserver"),
                    (b"content-type", MULTIPART_CONTENT.encode()),
                    (b"cookie", await editor_cookie()),
                ],
            },
        )
        await stalled.send_input(
            {"type": "http.request", "body": b"a", "more_body": True}
        )
        await asyncio.wait_for(upload_waiting.wait(), 5)
        life = ApplicationCommunicator(application, {"type": "lifespan"})
        await life.send_input({"type": "lifespan.startup"})
        self.assertEqual(
            (await life.receive_output())["type"], "lifespan.startup.complete"
        )
        try:
            async with asyncio.timeout(5):
                while True:
                    events = ApplicationCommunicator(
                        application,
                        {
                            "type": "http",
                            "root_path": "/pandect",
                            "path": "/pandect/events/health/",
                            "method": "GET",
                            "headers": [(b"host", b"testserver")],
                        },
                    )
                    ready = (await events.receive_output())["status"]
                    await events.receive_output()
                    await events.wait()
                    if ready == 200:
                        break
                    await asyncio.sleep(0.01)
            web = ApplicationCommunicator(
                application,
                {
                    "type": "http",
                    "path": "/health/",
                    "method": "GET",
                    "headers": [(b"host", b"testserver")],
                },
            )
            await web.send_input({"type": "http.request", "body": b""})
            self.assertEqual((await web.receive_output())["status"], 200)
            await web.receive_output()
            await web.wait()
        finally:
            await stalled.send_input({"type": "http.disconnect"})
            await stalled.wait()
            await life.send_input({"type": "lifespan.shutdown"})
            self.assertEqual(
                (await life.receive_output())["type"], "lifespan.shutdown.complete"
            )
            await life.wait()
