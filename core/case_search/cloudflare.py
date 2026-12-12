"""Bounded Cloudflare AI Search REST calls. URLs and item keys are server-owned."""

import json
import logging
import re
from contextlib import nullcontext
from datetime import UTC, timedelta
from functools import partial
from http.client import HTTPException
from threading import BoundedSemaphore
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, build_opener
from uuid import uuid4

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from cases.external import external_services_allowed
from cases.models import Case
from core.analysis.http import NoRedirect, bounded_transport
from core.models import GatewayRequest

from . import rate_limit

MAX_RESPONSE = 1024 * 1024
MATCH_THRESHOLD = 0.4
INVENTORY_PAGE_SIZE = 50
MAX_INVENTORY_PAGES = 10_000
_deadline_slots = BoundedSemaphore(8)
logger = logging.getLogger("pandect.providers")


def _request_operation(method, path, *, namespace, collection):
    if method == "POST" and path == "/search":
        return "search_query"
    if method == "POST" and path == "/items":
        return "search_index"
    action = {"GET": "read", "POST": "create", "PUT": "update", "DELETE": "delete"}.get(
        method, "request"
    )
    if namespace:
        resource = "namespace"
    elif collection:
        resource = "instances"
    elif path.startswith("/items"):
        resource = "items"
    elif path.startswith("/jobs"):
        resource = "sync"
    else:
        resource = "index"
    return f"{action}_{resource}"


def instance_settings(keyword_match_mode):
    """Creation settings for a private index of Pandect text receipts."""
    return {
        "public_endpoint_params": {"enabled": False},
        "embedding_model": "@cf/qwen/qwen3-embedding-0.6b",
        "index_method": {"vector": True, "keyword": True},
        "indexing_options": {
            "keyword_tokenizer": "porter",
            "file_summary": False,
            "use_ocr": False,
        },
        "chunk": True,
        "chunk_size": 256,
        "chunk_overlap": 10,
        "fusion_method": "rrf",
        "retrieval_options": {"keyword_match_mode": keyword_match_mode, "boost_by": []},
        "score_threshold": MATCH_THRESHOLD,
        "max_num_results": 10,
        "cache": False,
        "rewrite_query": False,
        "reranking": False,
        "custom_metadata": [
            {"field_name": key, "data_type": value}
            for key, value in (
                ("pub", "number"),
                ("from_at", "number"),
                ("to_at", "number"),
                ("kind", "text"),
                ("surface", "text"),
            )
        ],
    }


class HostedSearchError(Exception):
    def __init__(self, code, *, retry_at=None, provider_throttled=False):
        self.code = code
        self.retry_at = retry_at
        self.provider_throttled = provider_throttled
        super().__init__(code)


def destination():
    config = settings.PANDECT_CLOUDFLARE_SEARCH
    return {key: config.get(key, "") for key in ("account", "namespace")}


def configured_destination():
    current = destination()
    if (
        settings.PANDECT_CLOUDFLARE_SEARCH.get("token")
        and re.fullmatch(r"[0-9a-fA-F]{32}", current["account"])
        and re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,26}[a-z0-9])?", current["namespace"])
    ):
        return current
    return None


def check_external_services(index):
    if settings.PANDECT_AIRGAP:
        raise HostedSearchError("search_disabled")
    case = (
        Case.objects.filter(pk=index.case_key)
        .only("external_ai_enabled", "external_ai_revision", "deletion_requested_at")
        .first()
    )
    if index.retired and case is None:
        return  # A deleted case can leave a cleanup receipt.
    if (
        case is None
        or not external_services_allowed(case)
        or (not index.retired and case.external_ai_revision != index.revision)
    ):
        raise HostedSearchError("search_disabled")


def check_deadline(deadline):
    if deadline is None:
        return None
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise HostedSearchError("search_deadline")
    return remaining


def request(
    index,
    method,
    path="",
    *,
    payload=None,
    file=None,
    collection=False,
    namespace=False,
    missing_ok=False,
    allow_conflict=False,
    authorize_transfer=None,
    usage_callback=None,
    deadline=None,
    include_result_info=False,
    _budget=None,
):
    check_deadline(deadline)
    if settings.PANDECT_AIRGAP:
        raise HostedSearchError("search_disabled")
    config = settings.PANDECT_CLOUDFLARE_SEARCH
    if (
        not config.get("token")
        or config.get("account") != index.account
        or not re.fullmatch(r"[0-9a-fA-F]{32}", index.account)
        or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,26}[a-z0-9])?", index.namespace)
    ):
        raise HostedSearchError("search_configuration")
    url = (
        f"https://api.cloudflare.com/client/v4/accounts/{index.account}"
        f"/ai-search/namespaces/{index.namespace}"
    )
    if not namespace:
        url += "/instances"
    if not (namespace or collection):
        url += "/" + index.instance
    track = method == "POST" and path in ("/search", "/items")
    headers = {
        "Authorization": "Bearer " + config["token"],
        "cf-aig-collect-log": "false",
        "cf-aig-collect-log-payload": "false",
        "cf-aig-skip-cache": "true",
    }
    body = None
    if file:
        filename, content, metadata = file
        boundary = uuid4().hex
        headers["Content-Type"] = "multipart/form-data; boundary=" + boundary
        body = (
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
            f'filename="{filename}"\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n'
            f"{content}\r\n--{boundary}\r\nContent-Disposition: form-data; "
            f'name="metadata"\r\n\r\n{json.dumps(metadata)}\r\n--{boundary}--\r\n'
        ).encode()
    elif payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload).encode()
    timing = {"deadline": deadline} if deadline is not None else {}
    budget_scope = nullcontext(_budget) if _budget else rate_limit.budget(index.account)
    with budget_scope as budget:
        if _budget is None and (retry_at := budget.reserve(3 if track else 1)):
            raise HostedSearchError("search_rate_limit", retry_at=retry_at)
        if track:
            # Public routing can change on either resource after provisioning.
            private_namespace(index, _budget=budget, **timing)
            private_instance(index, request(index, "GET", _budget=budget, **timing))
        if (_budget or track) and (retry_at := budget.cooldown()):
            raise HostedSearchError("search_rate_limit", retry_at=retry_at)
        check_deadline(deadline)
        if track:
            authorize_transfer()
        check_external_services(index)

        outcome = "unavailable"
        response_bytes = 0
        started = monotonic()
        try:
            reply, response_bytes = exchange(
                Request(url + path, data=body, method=method, headers=headers),
                missing_ok,
                allow_conflict,
                **timing,
            )
            outcome = "complete"
            if reply is None or include_result_info:
                return reply
            return reply.get("result")
        except HostedSearchError as exc:
            outcome = exc.code
            if exc.provider_throttled and exc.retry_at is not None:
                exc.retry_at = budget.throttle(exc.retry_at)
            raise
        finally:
            operation = _request_operation(
                method, path, namespace=namespace, collection=collection
            )
            if outcome != "complete" or track or method != "GET":
                log_outcome = (
                    outcome
                    if outcome
                    in {
                        "complete",
                        "search_rate_limit",
                        "search_unavailable",
                        "search_response_invalid",
                        "search_deadline",
                    }
                    else "unavailable"
                )
                logger.log(
                    logging.INFO if outcome == "complete" else logging.WARNING,
                    "event=provider_attempt_finished provider=cloudflare_search "
                    "operation=%s target=HostedSearchIndex/%s case_id=%s "
                    "outcome=%s elapsed_ms=%d",
                    operation,
                    index.pk,
                    index.case_key,
                    log_outcome,
                    (monotonic() - started) * 1000,
                )
            if track:
                usage = (operation, outcome, len(body or b""), response_bytes)
                if usage_callback is None:
                    defer_usage(index.case_key, [usage])
                else:
                    usage_callback(usage)


def defer_usage(case_id, attempts):
    """Release the index lock before taking the case lock for accounting."""
    if not attempts:
        return
    receipts = [(str(uuid4()), *attempt) for attempt in attempts]

    def save_usage():
        from .lifecycle import retry_usage

        try:
            record_usage_batch(case_id, receipts)
        except Exception:
            # The write may have committed before the connection failed.
            # Always reuse its UUIDs, and never log provider or database text.
            logger.warning(
                "event=search_accounting_deferred case_id=%s count=%d",
                case_id,
                len(receipts),
            )
            retry_usage.enqueue(str(case_id), receipts)

    transaction.on_commit(save_usage, robust=True)


@transaction.atomic
def record_usage_batch(case_id, receipts):
    case = Case.objects.select_for_update(no_key=True).filter(pk=case_id).first()
    if case:
        GatewayRequest.objects.bulk_create(
            [
                GatewayRequest(
                    id=key,
                    case=case,
                    operation=operation,
                    model="cloudflare-ai-search",
                    status=status,
                    request_bytes=sent,
                    response_bytes=received,
                )
                for key, operation, status, sent, received in receipts
            ],
            ignore_conflicts=True,
        )


def exchange(req, missing_ok, allow_conflict, *, deadline=None):
    if deadline is None:
        return _exchange(req, missing_ok, allow_conflict, deadline)
    try:
        value = bounded_transport(
            partial(_exchange, req, missing_ok, allow_conflict, deadline),
            slots=_deadline_slots,
            timeout=check_deadline(deadline),
        )
    except TimeoutError:
        raise HostedSearchError("search_deadline") from None
    except OSError:
        raise HostedSearchError("search_unavailable") from None
    check_deadline(deadline)
    return value


def _exchange(req, missing_ok, allow_conflict, deadline):
    remaining = check_deadline(deadline)
    timeout = 15 if remaining is None else min(15, remaining)
    try:
        with build_opener(NoRedirect()).open(req, timeout=timeout) as response:
            if deadline is None:
                raw = response.read(MAX_RESPONSE + 1)
            else:
                raw = bytearray()
                while len(raw) <= MAX_RESPONSE:
                    check_deadline(deadline)
                    chunk = response.read1(min(65536, MAX_RESPONSE + 1 - len(raw)))
                    if not chunk:
                        break
                    raw.extend(chunk)
                check_deadline(deadline)
    except HTTPError as exc:
        retry_after = exc.headers.get("Retry-After") if exc.headers else None
        job_delay = _sync_cooldown(req, exc, retry_after)
        exc.close()
        if exc.code == 429:
            raise HostedSearchError(
                "search_rate_limit",
                retry_at=job_delay
                or rate_limit.retry_deadline(retry_after, timezone.now()),
                provider_throttled=job_delay is None,
            ) from None
        if missing_ok and exc.code == 404:
            return None, 0
        if allow_conflict and exc.code == 409:
            return None, 0
        raise HostedSearchError("search_unavailable") from None
    except OSError, HTTPException:
        check_deadline(deadline)
        raise HostedSearchError("search_unavailable") from None
    if len(raw) > MAX_RESPONSE:
        raise HostedSearchError("search_response_invalid")
    if not raw and req.get_method() == "DELETE":
        return None, 0
    try:
        value = json.loads(raw)
    except ValueError, RecursionError:
        raise HostedSearchError("search_response_invalid") from None
    if not isinstance(value, dict) or value.get("success") is not True:
        raise HostedSearchError("search_response_invalid")
    if req.get_method() == "GET" and value.get("result") is None:
        raise HostedSearchError("search_response_invalid")
    return value, len(raw)


def _sync_cooldown(req, response, retry_after):
    if (
        response.code != 429
        or response.fp is None
        or req.get_method() != "POST"
        or not req.full_url.endswith("/jobs")
    ):
        return None
    try:
        payload = json.loads(response.read(4096))
    except ValueError, OSError, HTTPException, RecursionError:
        return None
    errors = payload.get("errors") if isinstance(payload, dict) else None
    if isinstance(errors, list) and any(
        isinstance(error, dict) and error.get("code") == 7020 for error in errors
    ):
        now = timezone.now()
        return rate_limit.retry_deadline(retry_after or "30", now)
    return None


def inventory_page(index, page):
    """Read one complete page, including Cloudflare's inventory total."""
    if not 1 <= page <= MAX_INVENTORY_PAGES:
        raise HostedSearchError("search_inventory_limit")
    reply = request(
        index,
        "GET",
        f"/items?page={page}&per_page={INVENTORY_PAGE_SIZE}&sort_by=modified_at",
        include_result_info=True,
    )
    rows, info = reply.get("result"), reply.get("result_info")
    if not isinstance(info, dict) or not isinstance(rows, list):
        raise HostedSearchError("search_response_invalid")
    if any(type(info.get(key)) is not int for key in ("total_count", "page", "count")):
        raise HostedSearchError("search_response_invalid")
    total = info["total_count"]
    if total < 0:
        raise HostedSearchError("search_response_invalid")
    if total > MAX_INVENTORY_PAGES * INVENTORY_PAGE_SIZE:
        raise HostedSearchError("search_inventory_limit")
    remaining = max(0, total - (page - 1) * INVENTORY_PAGE_SIZE)
    if (
        info["page"] != page
        or info["count"] != len(rows)
        or info.get("per_page", INVENTORY_PAGE_SIZE) != INVENTORY_PAGE_SIZE
        or len(rows) != min(INVENTORY_PAGE_SIZE, remaining)
        or any(not isinstance(row, dict) for row in rows)
    ):
        raise HostedSearchError("search_response_invalid")
    return rows, total


def private_namespace(index, *, _budget=None, deadline=None):
    timing = {"deadline": deadline} if deadline is not None else {}
    namespace = request(index, "GET", namespace=True, _budget=_budget, **timing)
    if not isinstance(namespace, dict) or namespace.get("name") != index.namespace:
        raise HostedSearchError("search_instance_private")
    endpoint = namespace.get("public_endpoint_params")
    if endpoint is not None and (
        not isinstance(endpoint, dict) or endpoint.get("enabled") is not False
    ):
        raise HostedSearchError("search_instance_private")


def private_instance(index, instance):
    if (
        not isinstance(instance, dict)
        or instance.get("id") != index.instance
        or not isinstance(instance.get("public_endpoint_params"), dict)
        or instance["public_endpoint_params"].get("enabled") is not False
    ):
        raise HostedSearchError("search_instance_private")
    if index.r2_bucket:
        from . import r2

        source_params = instance.get("source_params")
        if (
            instance.get("namespace") != index.namespace
            or instance.get("type") != "r2"
            or instance.get("source") != index.r2_bucket
            or not isinstance(source_params, dict)
            or source_params.get("prefix") not in (None, "", r2.prefix(index))
            or source_params.get("r2_jurisdiction") not in (None, "default")
            or source_params.get("include_items") != [r2.prefix(index) + "**"]
            or source_params.get("exclude_items") not in (None, [])
        ):
            raise HostedSearchError("search_instance_private")


def r2_instance_source(index):
    from . import r2

    if not index.r2_bucket or r2.configured_source(index.account) != index.r2_bucket:
        raise HostedSearchError("search_configuration")
    return {
        "type": "r2",
        "source": index.r2_bucket,
        "source_params": {"include_items": [r2.prefix(index) + "**"]},
        "token_id": settings.PANDECT_CLOUDFLARE_SEARCH["r2_token_id"],
    }


def ensure_instance(index, authorize):
    authorize()
    private_namespace(index)
    authorize()
    instance = request(index, "GET", missing_ok=True)
    if instance is None:
        authorize()
        instance = request(
            index,
            "POST",
            collection=True,
            allow_conflict=True,
            payload={
                "id": index.instance,
                **instance_settings(index.keyword_match_mode),
                **(r2_instance_source(index) if index.r2_bucket else {}),
            },
        )
        if instance is None or index.r2_bucket:
            authorize()
            instance = request(index, "GET")
    private_instance(index, instance)
    if index.r2_bucket:
        pause_r2_instance(index, instance, authorize)


def pause_r2_instance(index, instance, authorize):
    if instance.get("paused") is not True:
        authorize()
        request(index, "PUT", payload={"paused": True})
        authorize()
        instance = request(index, "GET")
        private_instance(index, instance)
        if instance.get("paused") is not True:
            raise HostedSearchError("search_unavailable")


def assert_r2_route(index, authorize=None, *, pause=False):
    if not index.r2_bucket:
        raise HostedSearchError("search_configuration")
    if authorize is None:
        authorize = partial(check_external_services, index)
    authorize()
    private_namespace(index)
    authorize()
    instance = request(index, "GET")
    private_instance(index, instance)
    if pause:
        pause_r2_instance(index, instance, authorize)


def source_id(index):
    return f"r2:{index.r2_bucket}" if index.r2_bucket else "builtin"


def r2_item(index, filename):
    """Confirm one indexed object by its exact source and case-scoped R2 key."""
    from . import r2

    if not index.r2_bucket:
        raise HostedSearchError("search_configuration")
    source, key = source_id(index), r2.key(index, filename)
    query = urlencode({"source": source, "key": key})
    reply = request(index, "GET", f"/items?{query}", include_result_info=True)
    if not isinstance(reply, dict) or reply.get("success") is not True:
        raise HostedSearchError("search_response_invalid")
    rows, info = reply.get("result"), reply.get("result_info")
    if (
        not isinstance(rows, list)
        or len(rows) > 1
        or not isinstance(info, dict)
        or any(type(info.get(k)) is not int for k in ("page", "count", "total_count"))
        or info["page"] != 1
        or info["count"] != len(rows)
        or info["total_count"] != len(rows)
    ):
        raise HostedSearchError("search_response_invalid")
    if not rows:
        return None
    row = rows[0]
    if (
        not isinstance(row, dict)
        or row.get("source_id") != source
        or row.get("key") != key
        or not isinstance(row.get("id"), str)
    ):
        raise HostedSearchError("search_response_invalid")
    item_path(row["id"])
    return row


def receipt_filename(index, remote_key):
    if not isinstance(remote_key, str):
        return None
    if index.r2_bucket:
        from . import r2

        prefix = r2.prefix(index)
        if not remote_key.startswith(prefix):
            return None
        remote_key = remote_key.removeprefix(prefix)
    if not remote_key or "/" in remote_key:
        return None
    return remote_key


def start_sync(index, batch_id, authorize):
    """Start a source job or recover the acknowledgment for this committed batch."""
    assert_r2_route(index, authorize)
    description = f"pandect:{batch_id}"
    authorize()
    jobs = request(index, "GET", "/jobs?per_page=50")
    if not isinstance(jobs, list) or any(not isinstance(job, dict) for job in jobs):
        raise HostedSearchError("search_response_invalid")
    job = next(
        (
            job
            for job in jobs
            if job.get("source") == "user" and job.get("description") == description
        ),
        None,
    )

    def defer_for_active_job(active_job):
        job_path(active_job.get("id"))
        raise HostedSearchError(
            "search_rate_limit", retry_at=timezone.now() + timedelta(seconds=30)
        )

    if job is None:
        for other in jobs:
            if other.get("ended_at") is None:
                defer_for_active_job(other)
        authorize()
        job = request(index, "POST", "/jobs", payload={"description": description})
    if not isinstance(job, dict):
        raise HostedSearchError("search_response_invalid")
    if job.get("source") != "user" or job.get("description") != description:
        # Cloudflare can acknowledge POST with the already-running job.
        if job.get("source") in ("schedule", "user") and job.get("ended_at") is None:
            defer_for_active_job(job)
        raise HostedSearchError("search_response_invalid")
    job_id = job.get("id")
    job_path(job_id)
    return job_id


def job_timestamp(value):
    try:
        parsed = parse_datetime(value) if isinstance(value, str) else None
    except ValueError, OverflowError:
        return None
    # The Jobs API can return UTC datetimes without an offset.
    if parsed is not None and timezone.is_naive(parsed):
        return parsed.replace(tzinfo=UTC)
    return parsed


def sync_status(index, job_id, batch_id, authorize):
    authorize()
    job = request(index, "GET", job_path(job_id))
    if (
        not isinstance(job, dict)
        or job.get("id") != job_id
        or job.get("source") != "user"
        or job.get("description") != f"pandect:{batch_id}"
    ):
        raise HostedSearchError("search_response_invalid")
    ended = job.get("ended_at")
    if ended is not None and job_timestamp(ended) is None:
        raise HostedSearchError("search_response_invalid")
    # A job can end with individual indexing failures. Inventory must still
    # establish which source objects are indexed and which have been removed.
    return ended is not None, job_timestamp(job.get("last_seen_at"))


def job_path(job_id):
    if not isinstance(job_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", job_id):
        raise HostedSearchError("search_response_invalid")
    return "/jobs/" + quote(job_id, safe="")


def item_path(remote_id):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", remote_id):
        raise HostedSearchError("search_response_invalid")
    return "/items/" + quote(remote_id, safe="")
