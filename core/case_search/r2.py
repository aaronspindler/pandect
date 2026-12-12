"""Private, case-scoped storage of derived search passages in Cloudflare R2."""

import re
from functools import lru_cache, partial
from itertools import islice
from urllib.request import Request

from boto3.session import Session
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from django.conf import settings
from django.db import transaction
from django.views.decorators.debug import sensitive_variables

from config.r2 import valid_storage_options

from . import cloudflare, rate_limit
from .cloudflare import HostedSearchError
from .receipt_keys import RECEIPT_FILENAME

BATCH_LIMIT = 1_000
WRITE_WORKERS = 16


def configured_source(account):
    search = settings.PANDECT_CLOUDFLARE_SEARCH
    service_token = search.get("r2_token_id", "")
    if not service_token:
        return ""
    storage = settings.PANDECT_R2
    if (
        not valid_storage_options(storage)
        or account != storage["account_id"]
        or account != search.get("account")
        or not re.fullmatch(
            r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}",
            service_token,
        )
    ):
        raise HostedSearchError("search_configuration")
    return storage["bucket_name"]


def prefix(index):
    if not re.fullmatch(r"pc-[0-9a-f]{32}", index.instance):
        raise HostedSearchError("search_configuration")
    return f"ai-search/{index.instance}/"


def key(index, filename):
    if not isinstance(filename, str) or not RECEIPT_FILENAME.fullmatch(filename):
        raise HostedSearchError("search_inventory_unmanaged")
    return prefix(index) + filename


def _bucket(index):
    bucket = configured_source(index.account)
    if not bucket or index.r2_bucket != bucket:
        raise HostedSearchError("search_configuration")
    return bucket


@lru_cache(maxsize=4)
@sensitive_variables("access_key", "secret_key")
def _s3(account, access_key, secret_key):
    return Session().client(
        "s3",
        endpoint_url=f"https://{account}.r2.cloudflarestorage.com",
        region_name="auto",
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        config=Config(
            signature_version="s3v4",
            max_pool_connections=WRITE_WORKERS,
            s3={"addressing_style": "path"},
            connect_timeout=5,
            read_timeout=15,
            retries={"total_max_attempts": 1},
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        ),
    )


def _client(index):
    storage = settings.PANDECT_R2
    return _s3(index.account, storage["access_key"], storage["secret_key"])


@sensitive_variables("kwargs")
def _call(index, operation, *, missing_ok=False, **kwargs):
    bucket = _bucket(index)
    cloudflare.check_external_services(index)
    try:
        result = getattr(_client(index), operation)(Bucket=bucket, **kwargs)
    except ClientError as exc:
        if (
            missing_ok
            and exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 404
        ):
            return None
        raise HostedSearchError("search_unavailable") from None
    except BotoCoreError, OSError:
        raise HostedSearchError("search_unavailable") from None
    if not isinstance(result, dict):
        raise HostedSearchError("search_response_invalid")
    return result


def object_missing(index, filename):
    return (
        _call(index, "head_object", Key=key(index, filename), missing_ok=True) is None
    )


@sensitive_variables("headers", "token")
def verify_private(index):
    """Fail closed if the managed or custom bucket endpoints allow public reads."""
    if settings.PANDECT_AIRGAP:
        raise HostedSearchError("search_disabled")
    bucket = _bucket(index)
    token = settings.PANDECT_CLOUDFLARE_SEARCH.get("token")
    if not token:
        raise HostedSearchError("search_configuration")
    base = f"https://api.cloudflare.com/client/v4/accounts/{index.account}"
    base += f"/r2/buckets/{bucket}/domains"
    headers = {"Authorization": f"Bearer {token}"}
    with rate_limit.budget(index.account) as budget:
        if retry_at := budget.reserve(2):
            raise HostedSearchError("search_rate_limit", retry_at=retry_at)

        def domain_status(endpoint):
            if retry_at := budget.cooldown():
                raise HostedSearchError("search_rate_limit", retry_at=retry_at)
            cloudflare.check_external_services(index)
            try:
                response, _ = cloudflare.exchange(
                    Request(f"{base}/{endpoint}", headers=headers), False, False
                )
            except HostedSearchError as error:
                if error.retry_at is not None:
                    error.retry_at = budget.throttle(error.retry_at)
                raise
            result = response.get("result")
            if not isinstance(result, dict):
                raise HostedSearchError("search_response_invalid")
            return result

        managed = domain_status("managed")
        if managed.get("enabled") is not False:
            raise HostedSearchError("search_instance_private")
        domains = domain_status("custom").get("domains")
        if not isinstance(domains, list) or any(
            not isinstance(domain, dict) or domain.get("enabled") is not False
            for domain in domains
        ):
            raise HostedSearchError("search_instance_private")


@sensitive_variables("body", "content", "file")
def put(index, file, *, usage_callback=None):
    filename, content, metadata = file
    object_key = key(index, filename)
    body = content.encode("utf-8")
    status = None
    sent = len(body)
    try:
        _call(
            index,
            "put_object",
            Key=object_key,
            Body=body,
            ContentType="text/plain; charset=utf-8",
            CacheControl="private, no-store",
            Metadata={name: str(value) for name, value in metadata.items()},
        )
        status = "complete"
    except HostedSearchError as error:
        status = error.code
        if status in ("search_configuration", "search_disabled"):
            sent = 0
        raise
    finally:
        if status is not None:
            usage = ("search_index", status, sent, 0)
            if usage_callback is None:
                transaction.on_commit(
                    partial(cloudflare.record_usage, index.case_key, *usage)
                )
            else:
                usage_callback(usage)


def delete(index, filenames):
    filenames = list(islice(filenames, BATCH_LIMIT + 1))
    if len(filenames) > BATCH_LIMIT:
        raise ValueError("R2 case search batches are limited to 1,000 keys.")
    if not filenames:
        return
    keys = list(dict.fromkeys(key(index, filename) for filename in filenames))
    result = _call(
        index,
        "delete_objects",
        Delete={"Objects": [{"Key": name} for name in keys], "Quiet": False},
    )
    errors = result.get("Errors", [])
    if not isinstance(errors, list):
        raise HostedSearchError("search_response_invalid")
    if errors:
        raise HostedSearchError("search_unavailable")
    removed = result.get("Deleted")
    if (
        not isinstance(removed, list)
        or len(removed) != len(keys)
        or any(
            not isinstance(row, dict) or not isinstance(row.get("Key"), str)
            for row in removed
        )
        or {row["Key"] for row in removed} != set(keys)
    ):
        raise HostedSearchError("search_response_invalid")


def list_page(index, continuation=None):
    """Read only receipt filenames belonging to this exact index prefix."""
    folder = prefix(index)
    if continuation is not None and not _valid_cursor(continuation):
        raise HostedSearchError("search_response_invalid")
    params = {"ContinuationToken": continuation} if continuation is not None else {}
    result = _call(
        index, "list_objects_v2", Prefix=folder, MaxKeys=BATCH_LIMIT, **params
    )
    objects = result.get("Contents", [])
    truncated, count = result.get("IsTruncated"), result.get("KeyCount")
    next_page = result.get("NextContinuationToken")
    if (
        not isinstance(objects, list)
        or type(truncated) is not bool
        or type(count) is not int
        or count != len(objects)
        or count > BATCH_LIMIT
        or result.get("Prefix", folder) != folder
        or (
            truncated
            and (
                not objects or not _valid_cursor(next_page) or next_page == continuation
            )
        )
        or (not truncated and next_page is not None)
    ):
        raise HostedSearchError("search_response_invalid")
    filenames = []
    for row in objects:
        object_key = row.get("Key") if isinstance(row, dict) else None
        if not isinstance(object_key, str) or not object_key.startswith(folder):
            raise HostedSearchError("search_inventory_changed")
        filename = object_key.removeprefix(folder)
        if not RECEIPT_FILENAME.fullmatch(filename):
            raise HostedSearchError("search_inventory_unmanaged")
        filenames.append(filename)
    if len(set(filenames)) != len(filenames):
        raise HostedSearchError("search_response_invalid")
    return filenames, next_page


def _valid_cursor(value):
    return isinstance(value, str) and 0 < len(value) <= 4_096


def purge(index):
    """Delete a bounded head page, or confirm that the retired prefix is empty."""
    filenames, _ = list_page(index)
    if not filenames:
        return True
    delete(index, filenames)
    return False
