"""Hand completed request records to the private spool outside the HTTP path."""

import os
import sqlite3
from collections import deque
from contextlib import ExitStack
from datetime import UTC, datetime
from ipaddress import IPv4Network, IPv6Network, ip_network
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Event, Lock, Thread
from time import monotonic
from uuid import uuid4

from . import spool

QUEUE_SIZE = 512
BATCH_SIZE = 32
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


class RequestCapture:
    def __init__(
        self,
        *,
        spool_path,
        trusted_proxies,
        key,
        version,
        logger,
        ip_header="cf-connecting-ip",
        now=None,
    ):
        self.spool_path = spool_path
        self.trusted_proxies = trusted_proxies
        self.ip_header = ip_header
        self.key = key
        self.version = version
        self.logger = logger
        self.now = now or (lambda: datetime.now(UTC))
        self.queue = Queue(maxsize=QUEUE_SIZE)
        self.queue_bytes = 0
        self.queue_lock = Lock()
        self.stop_requested = Event()
        self.gap_lock = Lock()
        self.gaps = deque()
        self.open_gap_start = None
        self.dropped = 0
        self.last_gap_at = None
        self.last_progress = monotonic()
        self.spool_unavailable = False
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
        path = Path(os.environ.get("PANDECT_REQUEST_ACTIVITY_SPOOL", ""))
        key = os.environ.get("PANDECT_REQUEST_ACTIVITY_KEY", "").encode()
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
            not path.is_absolute()
            or len(key) < 32
            or not 1 <= version <= 9999
            or any(network.prefixlen == 0 for network in networks)
            or not ip_header.isascii()
            or not ip_header.replace("-", "").isalnum()
        ):
            raise ValueError("Invalid request activity settings")
        return cls(
            spool_path=path,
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
        self.stop_requested.set()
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

    def enqueue(self, event):
        event_id, payload = spool.encode_event(event)
        size = len(payload)
        try:
            with self.queue_lock:
                if (
                    self.stop_requested.is_set()
                    or self.queue_bytes + size > QUEUE_BYTES
                ):
                    raise Full
                self.queue.put_nowait((event_id, payload))
                self.queue_bytes += size
        except Full:
            self.note_gap()
            return False
        with self.gap_lock:
            self.open_gap_start = None
        return True

    def _next_batch(self, *, timeout=1):
        try:
            batch = [self.queue.get(timeout=timeout)]
        except Empty:
            return []
        for _ in range(BATCH_SIZE - 1):
            try:
                batch.append(self.queue.get_nowait())
            except Empty:
                break
        with self.queue_lock:
            self.queue_bytes -= sum(len(payload) for _, payload in batch)
        return batch

    def _write(self):
        with ExitStack() as locks:
            self._drain_spool(locks)

    def _monitor_status(self, *, unavailable):
        if self.monitor_unavailable != unavailable:
            self.monitor_unavailable = unavailable
            if unavailable:
                self.monitor_interruptions += 1
            self.health_changed.set()

    def _drain_spool(self, locks):
        slot = None
        producer = str(uuid4())
        batch = []
        gaps = []
        next_heartbeat = 0
        while (
            not self.stop_requested.is_set()
            or batch
            or gaps
            or not self.queue.empty()
            or self.gaps
        ):
            try:
                with spool.open_writer(self.spool_path) as db:
                    while (
                        not self.stop_requested.is_set()
                        or batch
                        or gaps
                        or not self.queue.empty()
                        or self.gaps
                    ):
                        if not batch:
                            # Register an idle producer immediately on startup.
                            batch = self._next_batch(
                                timeout=0 if next_heartbeat == 0 else 1
                            )
                        if batch or self.gaps or gaps or monotonic() >= next_heartbeat:
                            if not gaps:
                                with self.gap_lock:
                                    gaps = list(self.gaps)
                                    self.gaps.clear()
                            spool.write_batch(
                                db,
                                batch,
                                self.now().isoformat(),
                                self.last_gap_at,
                                gaps=gaps,
                            )
                            batch = []
                            gaps = []
                            if monotonic() >= next_heartbeat:
                                next_heartbeat = monotonic() + HEARTBEAT_SECONDS
                                try:
                                    if slot is None:
                                        slot = locks.enter_context(
                                            spool.producer_slot(self.spool_path)
                                        )
                                    spool.producer_heartbeat(
                                        db,
                                        self.spool_path,
                                        self.now(),
                                        slot=slot,
                                        producer=producer,
                                    )
                                except OSError, sqlite3.Error:
                                    self._monitor_status(unavailable=True)
                                else:
                                    self._monitor_status(unavailable=False)
                            self.spool_unavailable = False
                        self.last_progress = monotonic()
                    if slot is not None:
                        try:
                            spool.retire_producer(db, slot, producer)
                        except OSError, sqlite3.Error:
                            self._monitor_status(unavailable=True)
            except OSError, sqlite3.Error:
                self.spool_unavailable = True
                if self.stop_requested.wait(1):
                    if batch or gaps or not self.queue.empty() or self.gaps:
                        self.logger.warning(
                            "Request activity capture stopped with unpersisted records."
                        )
                    return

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
            problem = self.spool_unavailable or stalled
            dropped = self.dropped
            if (problem and not unhealthy) or dropped != reported_dropped:
                self.logger.warning(
                    "Request activity capture is degraded. Records dropped since "
                    "worker start: %d. Spool unavailable or stalled: %s.",
                    dropped,
                    problem,
                )
            elif not problem and unhealthy:
                self.logger.info("Request activity spool writes have recovered.")
            unhealthy = problem
            reported_dropped = dropped
            if self.stop_requested.is_set() and not self.writer.is_alive():
                return
