from contextlib import ExitStack, nullcontext
from io import BytesIO
from tempfile import NamedTemporaryFile
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from botocore.stub import ANY, Stubber
from django.core.files.base import ContentFile
from django.http import HttpResponse
from django.test import AsyncRequestFactory, RequestFactory, SimpleTestCase

from core.analysis.errors import AnalysisError
from core.evidence.responses import file_download
from core.r2_storage import PrivateR2Storage
from core.storage import verify_file_contents
from document.models import DocumentEvidence

KEY = "evidence/cases/case/imageevidence/media"
ACCOUNT_ID = "a" * 32
BUCKET = "openpandect"


class ObjectResponse(BytesIO):
    status = 200

    def __init__(self, contents, content_length=None):
        super().__init__(contents)
        self.headers = {}
        if content_length is not None:
            self.headers["Content-Length"] = str(content_length)


class PrivateR2StorageTests(SimpleTestCase):
    def setUp(self):
        self.storage = PrivateR2Storage(
            account_id=ACCOUNT_ID,
            bucket_name=BUCKET,
            access_key="synthetic-access-key",
            secret_key="synthetic-secret-key",
        )

    def test_reads_use_a_short_lived_sigv4_url_and_return_seekable_media(self):
        response = ObjectResponse(b"abcdef", content_length=6)
        with (
            patch(
                "core.r2_storage._read_opener.open", return_value=response
            ) as request,
            self.storage.open(KEY) as original,
        ):
            self.assertEqual(original.read(3), b"abc")
            original.seek(1)
            self.assertEqual(original.read(), b"bcdef")
            self.assertFalse(original.file.writable())
        self.assertTrue(original.closed)
        self.assertTrue(response.closed)
        request.assert_called_once()
        request_url = urlsplit(request.call_args.args[0])
        query = parse_qs(request_url.query)
        self.assertEqual(request_url.scheme, "https")
        self.assertEqual(request_url.netloc, f"{ACCOUNT_ID}.r2.cloudflarestorage.com")
        self.assertEqual(request_url.path, f"/{BUCKET}/{KEY}")
        self.assertEqual(query["X-Amz-Algorithm"], ["AWS4-HMAC-SHA256"])
        self.assertEqual(query["X-Amz-Expires"], ["60"])
        self.assertIn("X-Amz-Signature", query)

    def test_storage_paths_and_urls_cannot_be_published(self):
        with self.assertRaises(NotImplementedError):
            self.storage.path(KEY)
        with self.assertRaises(NotImplementedError):
            self.storage.url(KEY)

    def test_verification_bounds_spooling_even_if_the_object_was_replaced(self):
        record = DocumentEvidence(case_id=uuid4(), byte_size=5)
        record.file.name = f"evidence/cases/{record.case_id}/documentevidence/proof"
        record.file.storage = self.storage
        remote = ObjectResponse(b"larger", content_length=6)
        with (
            patch("core.r2_storage.monotonic", return_value=8),
            patch("core.storage.monotonic", return_value=8),
            patch("core.r2_storage._read_opener.open", return_value=remote) as request,
            patch.object(remote, "read1") as read,
            self.assertRaisesMessage(AnalysisError, "source_unavailable"),
        ):
            verify_file_contents(record, record.case_id, deadline=10)
        self.assertEqual(request.call_args.kwargs["timeout"], 2)
        read.assert_not_called()
        self.assertTrue(remote.closed)

    def test_download_head_uses_retained_metadata_without_storage_io(self):
        request = RequestFactory().head("/download/")
        case = SimpleNamespace(pk="case")
        source = SimpleNamespace(original_filename="original.txt", byte_size=6)
        original = SimpleNamespace(name=KEY, storage=self.storage)
        with (
            patch("core.evidence.responses.private_file", return_value=original),
            patch.object(self.storage, "open_download") as download,
        ):
            response = file_download(request, case, "document", source)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Length"], "6")
        self.assertEqual(
            response["Content-Disposition"], 'attachment; filename="original.txt"'
        )
        self.assertEqual(response.content, b"")
        download.assert_not_called()

    async def test_download_streams_asgi_chunks_and_closes_remote_object(self):
        request = AsyncRequestFactory().get("/download/")
        request.user = SimpleNamespace(pk="reader")
        case = SimpleNamespace(pk="case")
        source = SimpleNamespace(original_filename="original.txt", byte_size=6)
        original = SimpleNamespace(name=KEY, storage=self.storage)
        remote = ObjectResponse(b"abcdef", content_length=6)
        with (
            patch("core.evidence.responses.private_file", return_value=original),
            patch("core.evidence.responses._remote_slot", return_value=nullcontext()),
            patch("core.r2_storage._read_opener.open", return_value=remote),
            patch("core.r2_storage.CHUNK_BYTES", 2),
        ):
            response = file_download(request, case, "document", source)
            try:
                self.assertTrue(response.is_async)
                self.assertEqual(remote.tell(), 0)
                chunks = response.streaming_content
                self.assertEqual(await anext(chunks), b"ab")
                self.assertEqual(remote.tell(), 2)
            finally:
                response.close()
        self.assertTrue(remote.closed)

    def test_direct_download_rejects_mismatched_retained_length(self):
        remote = ObjectResponse(b"abcdef", content_length=6)
        with (
            patch("core.r2_storage._read_opener.open", return_value=remote),
            self.assertRaisesMessage(OSError, "does not match the retained original"),
            ExitStack() as cleanup,
        ):
            self.storage.open_download(KEY, 5, cleanup)
        self.assertTrue(remote.closed)

    def test_unavailable_download_logs_model_reference_without_private_details(self):
        request = RequestFactory().get("/download/")
        request.user = SimpleNamespace(pk=uuid4())
        case = SimpleNamespace(pk=uuid4())
        source = DocumentEvidence(case_id=case.pk, original_filename="private.txt")
        with (
            patch("core.evidence.responses.case_context", return_value={}),
            patch(
                "core.evidence.responses.private_file",
                side_effect=OSError("private backend error"),
            ),
            patch(
                "core.evidence.responses.render", return_value=HttpResponse(status=503)
            ) as render,
            self.assertLogs("pandect.storage", level="WARNING") as logs,
        ):
            file_download(request, case, "document", source)
        self.assertEqual(render.call_args.kwargs["status"], 503)
        message = logs.output[0]
        self.assertIn(f"target=DocumentEvidence/{source.pk}", message)
        self.assertIn(f"case_id={case.pk}", message)
        self.assertNotIn("private", message)

    def test_s3_upload_uses_a_private_uncached_object_and_supports_cleanup(self):
        client = self.storage.connection.meta.client
        object_parameters = {"Bucket": BUCKET, "Key": KEY}
        with Stubber(client) as stub:
            stub.add_client_error(
                "head_object",
                "404",
                http_status_code=404,
                expected_params=object_parameters,
            )
            stub.add_response(
                "put_object",
                {"ETag": '"test"'},
                {
                    **object_parameters,
                    "Body": ANY,
                    "CacheControl": "private, no-store",
                    "ContentType": "application/octet-stream",
                },
            )
            stub.add_response("delete_object", {}, object_parameters)
            self.assertEqual(self.storage.save(KEY, ContentFile(b"data")), KEY)
            self.storage.delete(KEY)
            stub.assert_no_pending_responses()

    def test_head_failure_has_a_recoverable_error_for_reads_and_uploads(self):
        client = self.storage.connection.meta.client
        operations = (
            lambda: self.storage.exists(KEY),
            lambda: self.storage.save(KEY, ContentFile(b"data")),
        )
        for operation in operations:
            with Stubber(client) as stub:
                stub.add_client_error(
                    "head_object",
                    "AccessDenied",
                    service_message="private provider detail",
                    http_status_code=403,
                    expected_params={"Bucket": BUCKET, "Key": KEY},
                )
                with self.assertRaisesMessage(
                    OSError, "Could not check private media in R2."
                ) as failure:
                    operation()
                self.assertNotIn("private provider detail", str(failure.exception))
                self.assertTrue(failure.exception.__suppress_context__)
                stub.assert_no_pending_responses()

    def test_put_failure_has_a_recoverable_error_without_provider_details(self):
        client = self.storage.connection.meta.client
        with Stubber(client) as stub:
            stub.add_client_error(
                "head_object",
                "404",
                http_status_code=404,
                expected_params={"Bucket": BUCKET, "Key": KEY},
            )
            stub.add_client_error(
                "put_object",
                "AccessDenied",
                service_message="private provider detail",
                http_status_code=403,
            )
            with self.assertRaisesMessage(
                OSError, "Could not save private media in R2."
            ) as failure:
                self.storage.save(KEY, ContentFile(b"data"))
            self.assertNotIn("private provider detail", str(failure.exception))
            self.assertTrue(failure.exception.__suppress_context__)
            stub.assert_no_pending_responses()

    def test_rejects_oversized_or_truncated_reads_and_closes_the_spool(self):
        for payload, announced_size in (
            (b"", 5),
            (b"12345", None),
            (b"12", 3),
        ):
            spool = NamedTemporaryFile(delete=False)
            with (
                self.subTest(payload=payload, announced_size=announced_size),
                self.settings(PANDECT_MAX_FILE_BYTES=4),
                patch(
                    "core.r2_storage._read_opener.open",
                    return_value=ObjectResponse(payload, announced_size),
                ),
                patch(
                    "core.r2_storage.NamedTemporaryFile",
                    return_value=spool,
                ),
                self.assertRaisesMessage(
                    OSError, "Could not read private media from R2."
                ),
            ):
                self.storage.open(KEY)
            self.assertTrue(spool.closed)

    def test_read_errors_omit_bearer_url_and_missing_objects_remain_not_found(self):
        for status, error_type in ((404, FileNotFoundError), (403, OSError)):
            failure = HTTPError(
                "https://example.invalid/?X-Amz-Signature=private-signature",
                status,
                "R2 failure",
                {},
                BytesIO(b"response"),
            )
            with (
                self.subTest(status=status),
                patch("core.r2_storage._read_opener.open", side_effect=failure),
                self.assertLogs("pandect.storage", level="WARNING") as logs,
                self.assertRaises(error_type) as caught,
            ):
                self.storage.open(KEY)
            self.assertNotIn("private-signature", str(caught.exception))
            self.assertTrue(caught.exception.__suppress_context__)
            self.assertIn(f"operation=open status={status}", logs.output[0])
            self.assertNotIn("private-signature", logs.output[0])
            self.assertNotIn(KEY, logs.output[0])
