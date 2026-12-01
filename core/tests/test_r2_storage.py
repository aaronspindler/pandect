from io import BytesIO
from tempfile import SpooledTemporaryFile
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from botocore.stub import ANY, Stubber
from django.core.files.base import ContentFile
from django.test import SimpleTestCase

from core.r2_storage import PrivateR2Storage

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
            patch("core.r2_storage.SPOOL_MEMORY_BYTES", 2),
            patch(
                "core.r2_storage._read_opener.open", return_value=response
            ) as request,
            self.storage.open(KEY) as original,
        ):
            self.assertEqual(original.read(3), b"abc")
            original.seek(1)
            self.assertEqual(original.read(), b"bcdef")
            self.assertTrue(original.file._rolled)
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
            spool = SpooledTemporaryFile(mode="w+b")
            with (
                self.subTest(payload=payload, announced_size=announced_size),
                self.settings(PANDECT_MAX_FILE_BYTES=4),
                patch(
                    "core.r2_storage._read_opener.open",
                    return_value=ObjectResponse(payload, announced_size),
                ),
                patch(
                    "core.r2_storage.SpooledTemporaryFile",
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
                self.assertRaises(error_type) as caught,
            ):
                self.storage.open(KEY)
            self.assertNotIn("private-signature", str(caught.exception))
            self.assertTrue(caught.exception.__suppress_context__)
