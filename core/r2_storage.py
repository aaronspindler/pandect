"""Private media storage with server-side presigned R2 reads."""

import logging
import os
from contextlib import ExitStack
from http.client import HTTPException
from tempfile import NamedTemporaryFile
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
logger = logging.getLogger("pandect.storage")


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
            logger.warning("event=storage_failed backend=r2 operation=exists")
            raise OSError("Could not check private media in R2.") from None

    @sensitive_variables("self", "content")
    def _save(self, name, content):
        started = monotonic()
        try:
            saved_name = super()._save(name, content)
        except BotoCoreError, ClientError, S3UploadFailedError:
            logger.warning(
                "event=storage_failed backend=r2 operation=write elapsed_ms=%d",
                (monotonic() - started) * 1000,
            )
            raise OSError("Could not save private media in R2.") from None
        logger.info(
            "event=storage_completed backend=r2 operation=write elapsed_ms=%d",
            (monotonic() - started) * 1000,
        )
        return saved_name

    @sensitive_variables("self", "signed_url")
    def _open_signed_response(self, name, *, deadline=None):
        name = self._normalize_name(clean_name(name))
        started = monotonic()
        try:
            signed_url = self.connection.meta.client.generate_presigned_url(
                "get_object",
                Params={"Bucket": self.bucket_name, "Key": name},
                ExpiresIn=SIGNED_URL_LIFETIME,
            )
            timeout = SOCKET_TIMEOUT
            if deadline is not None:
                timeout = min(timeout, deadline - monotonic())
                if timeout <= 0:
                    raise TimeoutError
            response = _read_opener.open(signed_url, timeout=timeout)
        except HTTPError as error:
            error.close()
            logger.warning(
                "event=storage_failed backend=r2 operation=open status=%d",
                error.code,
            )
            if error.code == 404:
                raise FileNotFoundError("The retained file is unavailable.") from None
            raise OSError("Could not read private media from R2.") from None
        except BotoCoreError, ClientError, HTTPException, OSError, ValueError:
            logger.warning("event=storage_failed backend=r2 operation=open")
            raise OSError("Could not read private media from R2.") from None
        logger.info(
            "event=storage_opened backend=r2 elapsed_ms=%d",
            (monotonic() - started) * 1000,
        )
        return response

    @sensitive_variables("self", "name", "metadata")
    def object_version(self, name):
        """Check the current private object before reusing verified playback."""
        key = self._normalize_name(clean_name(name))
        try:
            metadata = self.connection.meta.client.head_object(
                Bucket=self.bucket_name, Key=key
            )
        except BotoCoreError, ClientError:
            logger.warning("event=storage_failed backend=r2 operation=head")
            raise OSError("Could not check private media in R2.") from None
        tag = metadata.get("ETag")
        modified = metadata.get("LastModified")
        if not tag or tag.startswith("W/") or not modified:
            return None
        return (
            self.endpoint_url,
            self.bucket_name,
            tag,
            modified,
            metadata.get("ContentLength"),
            metadata.get("VersionId"),
        )

    def _open(self, name, mode="rb"):
        if mode not in {"r", "rb"}:
            raise ValueError("Use storage.save() to store new media.")
        return self.open_bounded(
            name, settings.PANDECT_MAX_FILE_BYTES, monotonic() + DOWNLOAD_DEADLINE
        )

    def open_bounded(self, name, limit, deadline):
        """Honor a tighter caller budget while spooling the remote object."""
        limit = min(limit, settings.PANDECT_MAX_FILE_BYTES)
        with ExitStack() as cleanup:
            with NamedTemporaryFile(prefix="pandect-media-", delete=False) as spool:
                try:
                    original = cleanup.enter_context(open(spool.name, "rb"))
                finally:
                    # Unlink before downloading so an interrupted read leaves no copy.
                    os.unlink(spool.name)
                with self._open_signed_response(name, deadline=deadline) as response:
                    try:
                        _copy_response(response, spool, limit, deadline)
                        spool.flush()
                    except HTTPException, OSError, ValueError:
                        logger.warning("event=storage_failed backend=r2 operation=read")
                        raise OSError("Could not read private media from R2.") from None
            cleanup.pop_all()
        return File(original, name)

    def open_download(self, name, expected_size, cleanup):
        """Open a bounded nonseekable read tied to the response lifetime."""
        deadline = monotonic() + DOWNLOAD_DEADLINE
        response = cleanup.enter_context(self._open_signed_response(name))
        try:
            size = int(response.headers["Content-Length"])
        except KeyError, TypeError, ValueError:
            logger.warning(
                "event=storage_failed backend=r2 operation=download "
                "outcome=unknown_size"
            )
            raise OSError("Private media size is unavailable.") from None
        if response.status != 200 or size != expected_size:
            logger.warning(
                "event=storage_failed backend=r2 operation=download "
                "outcome=unexpected_response status=%d",
                response.status,
            )
            raise OSError("Private media size does not match the retained original.")
        return R2Download(response, size, deadline)


class R2Download:
    def __init__(self, response, size, deadline):
        self.response = response
        self.remaining = size
        self.deadline = deadline

    def read_chunk(self):
        if not self.remaining:
            return b""
        try:
            if monotonic() >= self.deadline:
                raise OSError
            chunk = self.response.read1(min(CHUNK_BYTES, self.remaining))
            if not chunk or len(chunk) > self.remaining:
                raise OSError
        except HTTPException, OSError:
            logger.warning("event=storage_failed backend=r2 operation=download")
            raise OSError("Could not finish reading private media from R2.") from None
        self.remaining -= len(chunk)
        return chunk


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
