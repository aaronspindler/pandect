"""Commit protected request records to PostgreSQL off the event loop."""

import asyncio
import hmac
import json
import os
from collections import deque
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import UTC, datetime
from ipaddress import IPv4Network, IPv6Network, ip_network
from itertools import islice
from threading import Condition, Event, Lock, Thread
from time import monotonic
from uuid import uuid4

from django.conf import settings

from .store import StoreUnavailable, Writer

QUEUE_SIZE = 512
BATCH_SIZE = 32
ADMISSION_TIMEOUT = 0.5
HEARTBEAT_SECONDS = 5
MAX_GAP_INTERVALS = 128
QUEUE_BYTES = 16 * 1024 * 1024


def trusted_proxy_network(value):
    network = ip_network(value)
    if isinstance(network, IPv6Network):
        mapped = network.network_address.ipv4_mapped
        if mapped is not None:
            # Mapped socket peers are normalized to IPv4 before attribution.
            network = IPv4Network((mapped, network.prefixlen - 96))
    return network


@dataclass(frozen=True, slots=True)
class _Write:
    payload: str
    queued_at: str
    admission: Future | None


class RequestCapture:
    def __init__(
        self,
        *,
        trusted_proxies,
        key,
        version,
        logger,
        ip_header="cf-connecting-ip",
        now=None,
    ):
        self.trusted_proxies = trusted_proxies
        self.ip_header = ip_header
        self.key = key
        self.version = version
        self.logger = logger
        self.now = now or (lambda: datetime.now(UTC))
        self.queue = deque()
        self.queue_bytes = 0
        self.queue_changed = Condition()
        self.stop_requested = Event()
        self.gap_lock = Lock()
        self.gaps = deque()
        self.open_gap_start = None
        self.dropped = 0
        self.last_gap_at = None
        self.last_progress = monotonic()
        self.store_unavailable = False
        self.monitor_unavailable = False
        self.monitor_interruptions = 0
        self.health_changed = Event()
        self.writer = Thread(
            target=self._write, name="request-activity-writer", daemon=True
        )
        self.watchdog = Thread(
            target=self._watch, name="request-activity-watchdog", daemon=True
        )

    @classmethod
    def from_environment(cls, logger):
        key = os.environ.get("PANDECT_REQUEST_ACTIVITY_KEY", "").encode()
        if not key:
            key = hmac.digest(
                settings.SECRET_KEY.encode(),
                b"pandect.request_activity.fingerprint.v1",
                "sha256",
            )
        version = int(os.environ.get("PANDECT_REQUEST_ACTIVITY_KEY_VERSION", "1"))
        networks = tuple(
            trusted_proxy_network(network.strip())
            for network in os.environ.get(
                "PANDECT_REQUEST_ACTIVITY_TRUSTED_PROXIES", ""
            ).split(",")
            if network.strip()
        )
        ip_header = (
            os.environ.get(
                "PANDECT_REQUEST_ACTIVITY_CLIENT_IP_HEADER", "CF-Connecting-IP"
            )
            .strip()
            .lower()
        )
        if (
            len(key) < 32
            or not 1 <= version <= 9999
            or any(network.prefixlen == 0 for network in networks)
            or not ip_header.isascii()
            or not ip_header.replace("-", "").isalnum()
        ):
            raise ValueError("Invalid request activity settings")
        return cls(
            trusted_proxies=networks,
            ip_header=ip_header,
            key=key,
            version=version,
            logger=logger,
        )

    def start(self):
        self.watchdog.start()
        try:
            self.writer.start()
        except RuntimeError:
            self.stop_requested.set()
            self.health_changed.set()
            raise

    def stop(self):
        with self.queue_changed:
            self.stop_requested.set()
            self.queue_changed.notify()
        self.writer.join(timeout=3)
        self.health_changed.set()
        if self.writer.is_alive():
            self.logger.warning(
                "Request activity capture stopped before its queue drained."
            )

    def note_gap(self):
        """Bound the in-memory history during outages, coalescing oldest intervals."""
        with self.gap_lock:
            timestamp = self.now().isoformat()
            self.dropped += 1
            # A corrected wall clock starts a separate observation. Preserve
            # the earlier interval and keep both UTC endpoints meaningful.
            if self.open_gap_start is None or timestamp < self.last_gap_at:
                self.open_gap_start = timestamp
            self.last_gap_at = timestamp
            if self.gaps and self.gaps[-1][0] == self.open_gap_start:
                self.gaps[-1] = (self.open_gap_start, timestamp)
            else:
                self.gaps.append((self.open_gap_start, timestamp))
            if len(self.gaps) > MAX_GAP_INTERVALS:
                first, second = self.gaps.popleft(), self.gaps.popleft()
                self.gaps.appendleft(
                    (min(first[0], second[0]), max(first[1], second[1]))
                )

    def _enqueue(self, event, admission):
        # Freeze the admission snapshot before dispatch can add the account or body.
        # ASCII JSON gives the queue a byte bound even for unusual header values.
        payload = json.dumps(event, ensure_ascii=True, separators=(",", ":"))
        with self.queue_changed:
            if (
                self.stop_requested.is_set()
                or len(self.queue) >= QUEUE_SIZE
                or self.queue_bytes + len(payload) > QUEUE_BYTES
            ):
                self.note_gap()
                return False
            self.queue.append(_Write(payload, self.now().isoformat(), admission))
            self.queue_bytes += len(payload)
            self.queue_changed.notify()
        if admission is None:
            with self.gap_lock:
                self.open_gap_start = None
        return True

    async def begin(self, event):
        admission = Future()
        if not self._enqueue(event, admission):
            return
        if not self.store_unavailable:
            try:
                async with asyncio.timeout(ADMISSION_TIMEOUT):
                    if await asyncio.shield(asyncio.wrap_future(admission)):
                        return
            except TimeoutError:
                pass
        # The queued record may still commit. From this point a hard process exit
        # can lose the request, so retain an interval of uncertain coverage.
        self.note_gap()

    def enqueue(self, event):
        return self._enqueue(event, None)

    def _commit(self, store, batch):
        starts = [entry for entry in batch if entry.admission is not None]
        if starts:
            store.begin([json.loads(entry.payload) for entry in starts])
            for entry in starts:
                if not entry.admission.done():
                    entry.admission.set_result(True)
        completed = [
            json.loads(entry.payload) for entry in batch if entry.admission is None
        ]
        if completed:
            store.write(completed)
        with self.queue_changed:
            for entry in batch:
                self.queue.popleft()
                self.queue_bytes -= len(entry.payload)

    def _write(self):
        producer = uuid4()
        store = None
        gaps = []
        next_heartbeat = 0
        try:
            while True:
                with self.queue_changed:
                    self.queue_changed.wait_for(
                        lambda: self.queue or self.stop_requested.is_set(),
                        timeout=max(0, next_heartbeat - monotonic()),
                    )
                    batch = list(islice(self.queue, BATCH_SIZE))
                stopping_at_start = self.stop_requested.is_set()
                try:
                    if store is None:
                        store = Writer()
                    if batch:
                        self._commit(store, batch)
                    self.store_unavailable = False
                    self.last_progress = monotonic()
                except StoreUnavailable:
                    self.store_unavailable = True
                    self.health_changed.set()
                    for entry in batch:
                        if entry.admission is not None and not entry.admission.done():
                            entry.admission.set_result(False)
                    if stopping_at_start:
                        # Leave the last heartbeat for the next producer to detect.
                        return
                    self.stop_requested.wait(1)
                    continue

                with self.queue_changed:
                    count = len(self.queue)
                    oldest = self.queue[0].queued_at if count else None
                    # Check both conditions before another completion can enter.
                    stopping = self.stop_requested.is_set() and not count
                if stopping or monotonic() >= next_heartbeat:
                    next_heartbeat = monotonic() + HEARTBEAT_SECONDS
                    was_unavailable = self.monitor_unavailable
                    try:
                        if not gaps:
                            with self.gap_lock:
                                gaps = list(self.gaps)
                                self.gaps.clear()
                        if gaps:
                            store.write_gaps(gaps)
                            gaps = []
                        store.heartbeat(producer, self.now(), count, oldest)
                        if stopping:
                            # A previous retry or the heartbeat itself may have
                            # overlapped new gap observations. Drain them before
                            # marking this producer's shutdown as clean.
                            with self.gap_lock:
                                if self.gaps:
                                    continue
                            store.retire(producer)
                        self.monitor_unavailable = False
                    except StoreUnavailable:
                        self.monitor_unavailable = True
                    if was_unavailable != self.monitor_unavailable:
                        self.monitor_interruptions += int(self.monitor_unavailable)
                        self.health_changed.set()
                if stopping:
                    return
        finally:
            if store is not None:
                store.close()
            self.health_changed.set()

    def _watch(self):
        unhealthy = False
        reported_dropped = 0
        reported_interruptions = 0
        monitor_was_unavailable = False
        while True:
            self.health_changed.wait(HEARTBEAT_SECONDS)
            self.health_changed.clear()
            interruptions = self.monitor_interruptions
            unavailable = self.monitor_unavailable
            if interruptions != reported_interruptions:
                self.logger.warning(
                    "Request activity producer monitoring interruptions since "
                    "worker start: %d. Monitoring unavailable: %s.",
                    interruptions,
                    unavailable,
                )
            if (
                monitor_was_unavailable or interruptions != reported_interruptions
            ) and not unavailable:
                self.logger.info("Request activity producer monitoring recovered.")
            monitor_was_unavailable = unavailable
            reported_interruptions = interruptions
            stalled = monotonic() - self.last_progress >= 3 * HEARTBEAT_SECONDS
            problem = self.store_unavailable or stalled
            dropped = self.dropped
            if (problem and not unhealthy) or dropped != reported_dropped:
                self.logger.warning(
                    "Request activity capture is degraded. Potential gaps since worker "
                    "start: %d. PostgreSQL writer unavailable or stalled: %s.",
                    dropped,
                    problem,
                )
            elif not problem and unhealthy:
                self.logger.info("Request activity writes have recovered.")
            unhealthy = problem
            reported_dropped = dropped
            if self.stop_requested.is_set() and not self.writer.is_alive():
                return
