"""Private media storage with server-side presigned R2 reads."""

from contextlib import ExitStack
from http.client import HTTPException
from tempfile import SpooledTemporaryFile
from time import monotonic
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, build_opener

from boto3.exceptions import S3UploadFailedError
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from django.conf import settings
from django.core.files.base import File
from django.views.decorators.debug import sensitive_variables
from storages.backends.s3 import S3Storage
from storages.utils import clean_name

SIGNED_URL_LIFETIME = 60
SOCKET_TIMEOUT = 30
DOWNLOAD_DEADLINE = 150
CHUNK_BYTES = 64 * 1024
SPOOL_MEMORY_BYTES = 8 * 1024 * 1024


class _RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_read_opener = build_opener(_RejectRedirects())


class PrivateR2Storage(S3Storage):
    """Keep R2 bearer URLs inside the server; views authorize each request."""

    @sensitive_variables("access_key", "secret_key")
    def __init__(self, *, account_id, bucket_name, access_key, secret_key):
        super().__init__(
            access_key=access_key,
            secret_key=secret_key,
            security_token=None,
            session_profile=None,
            endpoint_url=f"https://{account_id}.r2.cloudflarestorage.com",
            bucket_name=bucket_name,
            region_name="auto",
            location="",
            custom_domain=None,
            default_acl=None,
            object_parameters={"CacheControl": "private, no-store"},
            file_overwrite=False,
            gzip=False,
            client_config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                connect_timeout=5,
                read_timeout=SOCKET_TIMEOUT,
                retries={"mode": "standard", "total_max_attempts": 3},
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
            ),
        )

    def url(self, name, *args, **kwargs):
        raise NotImplementedError("Private media is served through Pandect views.")

    @sensitive_variables("self")
    def exists(self, name):
        try:
            return super().exists(name)
        except BotoCoreError, ClientError:
            raise OSError("Could not check private media in R2.") from None

    @sensitive_variables("self", "content")
    def _save(self, name, content):
        try:
            return super()._save(name, content)
        except BotoCoreError, ClientError, S3UploadFailedError:
            raise OSError("Could not save private media in R2.") from None

    @sensitive_variables("self", "signed_url")
    def _open(self, name, mode="rb"):
        if mode not in {"r", "rb"}:
            raise ValueError("Use storage.save() to store new media.")
        name = self._normalize_name(clean_name(name))
        limit = settings.PANDECT_MAX_FILE_BYTES
        deadline = monotonic() + DOWNLOAD_DEADLINE
        with ExitStack() as cleanup:
            spool = cleanup.enter_context(
                SpooledTemporaryFile(max_size=SPOOL_MEMORY_BYTES, mode="w+b")
            )
            try:
                signed_url = self.connection.meta.client.generate_presigned_url(
                    "get_object",
                    Params={"Bucket": self.bucket_name, "Key": name},
                    ExpiresIn=SIGNED_URL_LIFETIME,
                )
                with _read_opener.open(signed_url, timeout=SOCKET_TIMEOUT) as response:
                    _copy_response(response, spool, limit, deadline)
            except HTTPError as error:
                error.close()
                if error.code == 404:
                    raise FileNotFoundError(
                        "The retained file is unavailable."
                    ) from None
                raise OSError("Could not read private media from R2.") from None
            except BotoCoreError, ClientError, HTTPException, OSError, ValueError:
                raise OSError("Could not read private media from R2.") from None
            spool.seek(0)
            cleanup.pop_all()
        return File(spool, name)


def _copy_response(response, spool, limit, deadline):
    if response.status != 200:
        raise OSError
    size_header = response.headers.get("Content-Length")
    expected_size = int(size_header) if size_header is not None else None
    if expected_size is not None and not 0 <= expected_size <= limit:
        raise OSError
    size = 0
    while monotonic() < deadline:
        chunk = response.read1(min(CHUNK_BYTES, limit - size + 1))
        if not chunk:
            if expected_size is None or expected_size == size:
                return
            break
        size += len(chunk)
        if size > limit:
            break
        spool.write(chunk)
    raise OSError
