"""Hand completed request records to the private spool outside the HTTP path."""

import os
import sqlite3
from collections import deque
from datetime import UTC, datetime
from ipaddress import ip_network
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Event, Lock, Thread
from time import monotonic

from . import spool

QUEUE_SIZE = 512
BATCH_SIZE = 32
HEARTBEAT_SECONDS = 5
MAX_GAP_INTERVALS = 128
QUEUE_BYTES = 16 * 1024 * 1024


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
            ip_network(network.strip())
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
            raise

    def stop(self):
        self.stop_requested.set()
        self.writer.join(timeout=3)
        if self.writer.is_alive():
            self.logger.warning(
                "Request activity capture stopped before its queue drained."
            )

    def note_gap(self):
        """Bound the in-memory history during outages, coalescing oldest intervals."""
        with self.gap_lock:
            timestamp = self.now().isoformat()
            self.dropped += 1
            self.last_gap_at = timestamp
            if self.open_gap_start is None:
                self.open_gap_start = timestamp
            if self.gaps and self.gaps[-1][0] == self.open_gap_start:
                self.gaps[-1] = (self.open_gap_start, timestamp)
            else:
                self.gaps.append((self.open_gap_start, timestamp))
            if len(self.gaps) > MAX_GAP_INTERVALS:
                first, second = self.gaps.popleft(), self.gaps.popleft()
                self.gaps.appendleft((first[0], second[1]))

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

    def _next_batch(self):
        try:
            batch = [self.queue.get(timeout=1)]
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
                            batch = self._next_batch()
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
                            next_heartbeat = monotonic() + HEARTBEAT_SECONDS
                            self.spool_unavailable = False
                        self.last_progress = monotonic()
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
        while not self.stop_requested.wait(HEARTBEAT_SECONDS):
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
