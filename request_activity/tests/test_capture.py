import json
import logging
import os
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from ipaddress import ip_network
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from django.test import SimpleTestCase
from django.urls import reverse
from gunicorn.asgi.parser import CallbackRequest, PythonProtocol
from gunicorn.asgi.protocol import ASGIProtocol
from gunicorn.config import Config

from config.asgi import dispatch
from config.privacy import PrivateAccessLogger
from marketing.views import PUBLIC_PAGES
from request_activity import spool
from request_activity.capture import QUEUE_SIZE, RequestCapture
from request_activity.middleware import AuditRequest, RequestAuditMiddleware

NOW = datetime(2026, 11, 25, 12, tzinfo=UTC)
KEY = b"synthetic-32-byte-key-for-tests-only"
TRUSTED_PEER = "198.51.100.5"
FORWARDED_IP = "2001:db8::7"
BROWSER_HEADERS = (
    ("HOST", "openpandect.test"),
    ("USER-AGENT", " Synthetic   Browser "),
    ("ACCEPT-LANGUAGE", " en-CA "),
)


class RequestCaptureTests(SimpleTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "private.sqlite3"
        self.logger = Mock()
        self.capture = RequestCapture(
            spool_path=self.path,
            trusted_proxies=(ip_network("198.51.100.0/24"),),
            key=KEY,
            version=1,
            logger=self.logger,
            now=lambda: NOW,
        )

    def enqueue(self, *, path="/", headers=(), peer=TRUSTED_PEER, status=200):
        pairs = [(k.encode(), v.encode()) for k, v in [*BROWSER_HEADERS, *headers]]
        audit = AuditRequest(
            self.capture,
            {
                "type": "http",
                "path": path,
                "query_string": b"q=synthetic-query",
                "method": "GET",
                "client": (peer, 1234),
                "headers": pairs,
            },
        )
        audit.response_start(
            {"status": status, "headers": [(b"content-type", b"text/html")]}
        )
        audit.finish(True)

    def take_event(self):
        [(_, payload)] = self.capture._next_batch()
        return json.loads(payload)

    def test_origin_ip_and_fingerprint_are_independent(self):
        self.enqueue(headers=[("CF-CONNECTING-IP", FORWARDED_IP)])
        trusted = self.take_event()
        self.enqueue(headers=[("CF-CONNECTING-IP", FORWARDED_IP)], peer="192.0.2.45")
        untrusted = self.take_event()
        self.enqueue(
            headers=[
                ("CF-CONNECTING-IP", FORWARDED_IP),
                ("Cf-Connecting-Ip", FORWARDED_IP),
            ]
        )
        ambiguous = self.take_event()

        self.assertEqual(trusted["ip"], FORWARDED_IP)
        self.assertIsNone(untrusted["ip"])
        self.assertIsNone(ambiguous["ip"])
        self.assertRegex(trusted["fingerprint"], r"^v1:[0-9a-f]{64}$")
        self.assertEqual(trusted["fingerprint"], untrusted["fingerprint"])
        self.assertEqual(trusted["occurred_at"], NOW.isoformat())
        self.assertTrue(trusted["public_html"])

    def test_clock_rollback_preserves_disjoint_gap_observations(self):
        earlier = NOW - timedelta(minutes=5)
        self.capture.now = Mock(side_effect=[NOW, earlier])
        self.capture.note_gap()
        self.capture.note_gap()
        self.assertEqual(
            list(self.capture.gaps),
            [
                (NOW.isoformat(), NOW.isoformat()),
                (earlier.isoformat(), earlier.isoformat()),
            ],
        )
        oldest = earlier - timedelta(minutes=1)
        self.capture.now = lambda: oldest
        with patch("request_activity.capture.MAX_GAP_INTERVALS", 2):
            self.capture.note_gap()
        self.assertEqual(
            list(self.capture.gaps),
            [
                (earlier.isoformat(), NOW.isoformat()),
                (oldest.isoformat(), oldest.isoformat()),
            ],
        )

    def test_canonical_marketing_pages_count_as_public_visits(self):
        for name in PUBLIC_PAGES:
            with self.subTest(name=name):
                self.enqueue(path=reverse(f"marketing:{name}"))
                event = self.take_event()
                self.assertEqual(event["route"], name.replace("_", "-"))
                self.assertTrue(event["public_html"])

        for path in (
            reverse("marketing:sample_packet"),
            "/examples/dinner-packet.html",
            "/investigations/unknown/",
        ):
            with self.subTest(path=path):
                self.enqueue(path=path)
                event = self.take_event()
                self.assertEqual(event["route"], "other")
                self.assertFalse(event["public_html"])

    def test_headers_endpoints_and_rejected_hosts_are_recorded(self):
        self.enqueue(
            path="/cases/synthetic-case-id/",
            headers=[
                ("Cookie", "sessionid=synthetic-cookie"),
                ("X-Custom", "original"),
                ("x-custom", "second"),
            ],
        )
        event = self.take_event()
        self.assertEqual(event["route"], "cases")
        self.assertFalse(event["public_html"])
        details = event["details"]
        self.assertEqual(details["path"], "/cases/synthetic-case-id/")
        self.assertEqual(details["query"], "q=synthetic-query")
        self.assertEqual(
            details["headers"][-2:], [["X-Custom", "original"], ["x-custom", "second"]]
        )
        self.assertNotIn("synthetic-cookie", str(details))
        self.enqueue(headers=[("Host", "wrong.test")], status=400)
        self.assertEqual(self.take_event()["status"], 400)
        self.enqueue(headers=[("User-Agent", "synthetic-duplicate")])
        self.assertIsNone(self.take_event()["fingerprint"])

    def test_original_gunicorn_asgi_header_pairs_retain_duplicate_forwarded_ip(self):
        parser = PythonProtocol()
        parser.feed(
            b"GET /?q=synthetic-query HTTP/1.1\r\nHost: openpandect.test\r\n"
            b"CF-Connecting-IP: 2001:db8::1\r\nCF-Connecting-IP: 2001:db8::2\r\n\r\n"
        )
        request = CallbackRequest.from_parser(parser)
        protocol = object.__new__(ASGIProtocol)
        protocol._scope_addresses = None
        protocol._root_path = ""
        protocol.worker = Mock()
        scope = protocol._build_http_scope(
            request, ("127.0.0.1", 8000), (TRUSTED_PEER, 12345)
        )
        AuditRequest(self.capture, scope).finish(False)
        event = self.take_event()
        self.assertIsNone(event["ip"])
        self.assertEqual(
            [
                value
                for name, value in event["details"]["headers"]
                if name.lower() == "cf-connecting-ip"
            ],
            ["2001:db8::1", "2001:db8::2"],
        )

    def test_direct_connections_use_peer_and_retain_private_addresses(self):
        with patch.dict(
            os.environ,
            {
                "PANDECT_REQUEST_ACTIVITY_SPOOL": str(self.path),
                "PANDECT_REQUEST_ACTIVITY_KEY": KEY.decode(),
            },
            clear=True,
        ):
            self.capture = RequestCapture.from_environment(self.logger)
            self.enqueue(
                peer="192.168.1.10", headers=[("CF-Connecting-IP", FORWARDED_IP)]
            )
        event = self.take_event()
        self.assertEqual(event["ip"], "192.168.1.10")
        self.assertEqual(event["details"]["ip_source"], "peer")

    def test_trusted_networks_normalize_mapped_ipv4_prefixes_and_addresses(self):
        proxy_setting = "PANDECT_REQUEST_ACTIVITY_TRUSTED_PROXIES"
        with patch.dict(
            os.environ,
            {
                "PANDECT_REQUEST_ACTIVITY_KEY": KEY.decode(),
                "PANDECT_REQUEST_ACTIVITY_SPOOL": str(self.path),
                proxy_setting: (
                    "::ffff:192.0.2.64/122,::ffff:198.51.100.5,"
                    "203.0.113.0/25,2001:db8:3::/64"
                ),
            },
            clear=True,
        ):
            self.capture = RequestCapture.from_environment(self.logger)
            for peer, trusted in (
                ("::ffff:192.0.2.64", True),
                ("192.0.2.127", True),
                ("::ffff:192.0.2.128", False),
                ("198.51.100.5", True),
                ("::ffff:198.51.100.6", False),
                ("203.0.113.42", True),
                ("203.0.113.142", False),
                ("2001:db8:3::10", True),
                ("2001:db8:4::10", False),
            ):
                with self.subTest(peer=peer):
                    self.enqueue(
                        peer=peer, headers=[("CF-Connecting-IP", FORWARDED_IP)]
                    )
                    event = self.take_event()
                    self.assertEqual(event["ip"], FORWARDED_IP if trusted else None)
            for any_address in ("0.0.0.0/0", "::/0", "::ffff:0:0/96"):
                with self.subTest(network=any_address), self.assertRaises(ValueError):
                    os.environ[proxy_setting] = any_address
                    RequestCapture.from_environment(self.logger)

    def test_header_rules_apply_at_capture_and_fingerprints_survive_replay(self):
        custom = [("X-Partner-Context", "synthetic-value")]
        with patch.dict(
            os.environ, {"PANDECT_REQUEST_ACTIVITY_CREDENTIAL_HEADERS": ""}
        ):
            self.enqueue(headers=custom)
        with patch.dict(
            os.environ,
            {"PANDECT_REQUEST_ACTIVITY_CREDENTIAL_HEADERS": "x-partner-context"},
        ):
            self.enqueue(headers=custom)
            self.enqueue(headers=custom)
        self.capture.start()
        self.capture.stop()
        records = spool.read_batch(self.path, 3)
        first, second, third = [e["details"]["headers"][-1][1] for e in records]
        self.assertEqual(first, "synthetic-value")
        self.assertTrue(second.startswith("hmac-v1:"))
        self.assertEqual(second, third)

    def test_full_memory_buffer_drops_without_using_spool_or_logger(self):
        with patch.object(spool, "open_writer") as writer:
            for _index in range(QUEUE_SIZE + 1):
                self.enqueue()
        writer.assert_not_called()
        self.logger.assert_not_called()
        self.assertEqual(self.capture.queue.qsize(), QUEUE_SIZE)
        self.assertEqual(self.capture.dropped, 1)
        self.assertEqual(self.capture.last_gap_at, NOW.isoformat())

    def test_protected_source_headers_cannot_resurface_in_metadata_or_framing(self):
        signals = {
            "host": "private-host.test",
            "cf-connecting-ip": "192.0.2.234",
            "user-agent": "Mozilla/5.0 (Linux) Chrome/511.32",
            "sec-ch-ua": '"Google Chrome";v="541"',
            "sec-ch-ua-platform": '"Windows"',
            "sec-ch-ua-mobile": "?1",
            "x-forwarded-proto": "https",
        }
        for framing, value in (
            ("content-type", "multipart/form-data; boundary=private-boundary"),
            ("content-encoding", "identity"),
        ):
            with (
                self.subTest(framing=framing),
                patch.dict(
                    os.environ,
                    {
                        "PANDECT_REQUEST_ACTIVITY_CREDENTIAL_HEADERS": ",".join(
                            [*signals, framing]
                        )
                    },
                ),
            ):
                pairs = {**signals, framing: value}
                audit = AuditRequest(
                    self.capture,
                    {
                        "type": "http",
                        "method": "POST",
                        "path": "/",
                        "scheme": "https",
                        "client": (TRUSTED_PEER, 1234),
                        "server": ("private-host.test", 443),
                        "headers": [(k.encode(), v.encode()) for k, v in pairs.items()],
                    },
                )
                audit.observe_body(b"--private-boundary--\r\n", True)
                audit.finish(True)
                event = self.take_event()
                details = event["details"]
                for field in (
                    "scheme",
                    "server_host",
                    "server_port",
                    "browser",
                    "browser_version",
                    "operating_system",
                    "device_type",
                ):
                    self.assertIsNone(details[field])
                self.assertEqual(details["ip_source"], "unknown")
                self.assertIsNone(event["ip"])
                self.assertIsNone(event["fingerprint"])
                self.assertEqual(details["body"]["state"], "withheld")
                self.assertEqual(details["body"]["reason"], "protected_body_framing")
                self.assertEqual(details["body"]["captured_bytes"], 0)
                for _, retained in details["headers"]:
                    self.assertRegex(retained, r"^hmac-v1:[0-9a-f]{64}$")

    def test_body_capture_failure_still_publishes_metadata_and_flags_a_gap(self):
        audit = AuditRequest(
            self.capture, {"type": "http", "method": "POST", "path": "/cases/"}
        )
        with patch.object(audit.body, "feed", side_effect=OSError):
            audit.observe_body(b"abc", False)
            audit.observe_body(b"def", True)
        audit.response_start({"status": 201})
        audit.finish(True)
        event = self.take_event()
        self.assertEqual(event["status"], 201)
        self.assertEqual(event["details"]["body"]["state"], "unavailable")
        self.assertEqual(event["details"]["body"]["observed_bytes"], 6)
        self.assertEqual(event["details"]["body"]["captured_bytes"], 0)
        self.assertEqual(self.capture.dropped, 1)

    async def test_early_dispatch_error_publishes_or_flags_storage_failure(self):
        middleware = RequestAuditMiddleware(dispatch)
        middleware.started, middleware.capture = True, self.capture
        scope = {"type": "http", "method": "GET", "path": "/"}
        with patch("config.asgi.get_script_prefix", side_effect=ValueError("early")):
            with self.assertRaisesMessage(ValueError, "early"):
                await middleware(scope, None, None)
            event = self.take_event()
            self.assertEqual(event["details"]["outcome"], "interrupted")
            self.assertIsNone(event["status"])
            with patch.object(self.capture, "enqueue", side_effect=OSError):
                with self.assertRaisesMessage(ValueError, "early"):
                    await middleware(scope, None, None)
            self.assertEqual(self.capture.dropped, 1)

    def test_queue_byte_budget_and_distinct_loss_intervals(self):
        with patch("request_activity.capture.QUEUE_BYTES", 1):
            self.enqueue()
        self.enqueue()
        self.capture.now = lambda: NOW + timedelta(seconds=5)
        with patch("request_activity.capture.QUEUE_BYTES", 1):
            self.enqueue()
        self.capture.start()
        self.capture.stop()
        self.assertEqual(self.capture.dropped, 2)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM pending_gap").fetchone()[0], 2
            )

    def test_crashed_producer_is_detected_on_fast_restart_alongside_live_worker(self):
        with spool.open_writer(self.path) as db, spool.producer_slot(self.path) as live:
            spool.producer_heartbeat(db, self.path, NOW, slot=live, producer="healthy")
            script = """
import sys
from datetime import datetime
from pathlib import Path
from request_activity import spool
path = Path(sys.argv[1])
with spool.open_writer(path) as db, spool.producer_slot(path) as slot:
    now = datetime.fromisoformat(sys.argv[2])
    spool.producer_heartbeat(db, path, now, slot=slot, producer="crashed")
    print(slot, flush=True)
    sys.stdin.buffer.read()
"""
            with subprocess.Popen(
                [sys.executable, "-c", script, str(self.path), NOW.isoformat()],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
            ) as worker:
                try:
                    old_slot = int(worker.stdout.readline())
                    self.assertNotEqual(old_slot, live)
                finally:
                    worker.kill()
                    worker.wait(timeout=5)
            restart = NOW + timedelta(seconds=1)
            with spool.producer_slot(self.path) as new_slot:
                self.assertEqual(new_slot, old_slot)
                spool.producer_heartbeat(
                    db, self.path, restart, slot=new_slot, producer="replacement"
                )
                self.assertEqual(
                    spool.read_gap_batch(self.path, 10),
                    [(NOW.isoformat(), restart.isoformat())],
                )
                spool.retire_producer(db, new_slot, "replacement")
            with spool.producer_slot(self.path) as new_slot:
                spool.producer_heartbeat(
                    db, self.path, restart, slot=new_slot, producer="orderly"
                )
                spool.retire_producer(db, new_slot, "orderly")
            spool.retire_producer(db, live, "healthy")
            self.assertEqual(
                db.execute("SELECT count(*) FROM capture_producer").fetchone(), (0,)
            )
            self.assertEqual(len(list(self.path.parent.glob("*.producer-*"))), 2)
            self.assertEqual(
                spool.read_gap_batch(self.path, 10),
                [(NOW.isoformat(), restart.isoformat())],
            )

    def test_degraded_producer_remains_visible_until_its_own_heartbeat_recovers(self):
        with (
            spool.open_writer(self.path) as db,
            spool.producer_slot(self.path) as healthy,
            spool.producer_slot(self.path) as stalled,
        ):
            spool.write_batch(db, [], NOW.isoformat(), None)
            spool.producer_heartbeat(db, self.path, NOW, slot=healthy, producer="good")
            spool.producer_heartbeat(
                db, self.path, NOW, slot=stalled, producer="stalled"
            )
            now = NOW + timedelta(seconds=35)
            spool.producer_heartbeat(db, self.path, now, slot=healthy, producer="good")
            now += timedelta(seconds=15)
            spool.producer_heartbeat(db, self.path, now, slot=healthy, producer="good")
            health = spool.read_health(self.path)
            self.assertTrue(spool.heartbeat_is_stale(health["heartbeat_at"], now=now))
            self.assertEqual(health["last_gap_at"], now)
            now += timedelta(seconds=1)
            spool.producer_heartbeat(
                db, self.path, now, slot=stalled, producer="stalled"
            )
            self.assertFalse(
                spool.heartbeat_is_stale(
                    spool.read_health(self.path)["heartbeat_at"], now=now
                )
            )
            self.assertEqual(
                spool.read_gap_batch(self.path, 10),
                [(NOW.isoformat(), now.isoformat())],
            )
        # Loss of both producers also flags coverage while only the ingester remains.
        now += timedelta(seconds=1)
        spool.check_producers(self.path, now)
        self.assertEqual(spool.read_health(self.path)["last_gap_at"], now)

    def assert_capture_continues_during_monitor_failure(self, operation, error):
        original = getattr(spool, operation)
        attempts = []

        def monitor(*args, **kwargs):
            attempts.append(len(spool.read_batch(self.path, 10)))
            if len(attempts) in (1, 2, 4):
                raise error
            return original(*args, **kwargs)

        for i in range(4):
            self.capture.enqueue({"event_id": str(i)})
        self.capture.stop_requested.set()
        with (
            patch.object(spool, operation, side_effect=monitor),
            patch("request_activity.capture.BATCH_SIZE", 1),
            patch("request_activity.capture.HEARTBEAT_SECONDS", 0),
        ):
            self.capture._write()
        self.assertEqual(attempts[:3], [1, 2, 3])
        self.assertEqual(
            spool.read_batch(self.path, 10), [{"event_id": str(i)} for i in range(4)]
        )
        # The writer never waits for a potentially blocked logging handler.
        self.assertEqual(self.logger.method_calls, [])
        self.capture._watch()
        self.logger.warning.assert_any_call(
            "Request activity producer monitoring interruptions since "
            "worker start: %d. Monitoring unavailable: %s.",
            self.capture.monitor_interruptions,
            self.capture.monitor_unavailable,
        )
        self.assertEqual(self.capture.dropped, 0)
        return attempts

    def test_failure_to_acquire_a_producer_slot_does_not_block_event_writes(self):
        attempts = self.assert_capture_continues_during_monitor_failure(
            "producer_slot", PermissionError("slot unavailable")
        )
        self.assertEqual(attempts, [1, 2, 3])

    def test_initial_and_subsequent_monitor_sweep_failures_do_not_block_event_writes(
        self,
    ):
        attempts = self.assert_capture_continues_during_monitor_failure(
            "producer_heartbeat", sqlite3.OperationalError("monitor unavailable")
        )
        self.assertEqual(attempts, [1, 2, 3, 4])

    def test_queued_metadata_is_frozen_and_written_once(self):
        event = {"event_id": "synthetic", "headers": [["x-test", "été"]]}
        encoded = spool.encode_event(event)
        self.assertTrue(encoded[1].isascii())
        with patch("request_activity.spool.json.dumps", wraps=json.dumps) as dumps:
            self.assertTrue(self.capture.enqueue(event))
            self.assertEqual(self.capture.queue_bytes, len(encoded[1]))
            event["headers"].clear()
            batch = self.capture._next_batch()
            self.assertEqual(batch, [encoded])
            self.assertEqual(self.capture.queue_bytes, 0)
            with spool.open_writer(self.path) as db:
                spool.write_batch(db, batch, NOW.isoformat(), None)
                spool.write_batch(db, batch, NOW.isoformat(), None)
                self.assertEqual(
                    db.execute(
                        "SELECT event_id, payload FROM pending_request"
                    ).fetchall(),
                    [encoded],
                )
            dumps.assert_called_once()

    def test_browser_device_and_stable_existing_fingerprint(self):
        pairs = [
            (
                b"user-agent",
                b"Mozilla/5.0 (iPhone; CPU iPhone OS 16) "
                b"Version/16.3 Mobile Safari/604.1",
            ),
            (b"accept-language", b"en-CA"),
        ]

        def record(additional):
            audit = AuditRequest(
                self.capture,
                {
                    "type": "http",
                    "method": "GET",
                    "path": "/",
                    "headers": [*pairs, *additional],
                },
            )
            return audit.event

        first = record([(b"sec-fetch-dest", b"document")])
        second = record([(b"sec-fetch-dest", b"image")])
        d = first["details"]
        self.assertEqual(
            (
                d["browser"],
                d["browser_version"],
                d["operating_system"],
                d["device_type"],
            ),
            ("Safari", "16.3", "iOS", "mobile"),
        )
        self.assertEqual(first["fingerprint"], second["fingerprint"])

    def test_shutdown_drains_pending_events_into_private_spool(self):
        self.enqueue(headers=[("CF-CONNECTING-IP", FORWARDED_IP)])
        self.capture.last_gap_at = NOW.isoformat()
        self.capture.start()
        self.capture.stop()
        events = spool.read_batch(self.path, 10)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["ip"], FORWARDED_IP)
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)
        health = spool.read_health(self.path)
        self.assertEqual(
            {
                field: health[field]
                for field in (
                    "heartbeat_at",
                    "last_gap_at",
                    "queued_oldest_at",
                    "queued_count",
                )
            },
            {
                "heartbeat_at": NOW,
                "last_gap_at": NOW,
                "queued_oldest_at": NOW,
                "queued_count": 1,
            },
        )
        self.assertEqual(spool.read_batch(self.path, 10), events)
        spool.acknowledge(self.path, [events[0]["event_id"]])
        self.assertEqual(spool.read_batch(self.path, 10), [])
        self.assertEqual(spool.read_health(self.path)["queued_count"], 0)

    def test_sqlite_capacity_preserves_committed_events(self):
        self.enqueue()
        event = self.take_event()
        self.enqueue()
        too_large = self.take_event()
        too_large["route"] = "synthetic" * 100_000
        with (
            patch.object(spool, "MAX_BYTES", 64 * 1024),
            spool.open_writer(self.path) as db,
        ):
            spool.write_batch(db, [spool.encode_event(event)], NOW.isoformat(), None)
            with self.assertRaises(sqlite3.OperationalError):
                spool.write_batch(
                    db, [spool.encode_event(too_large)], NOW.isoformat(), None
                )
            self.assertEqual(spool.read_batch(self.path, 10), [event])
            spool.acknowledge(self.path, [event["event_id"]])
            self.assertEqual(spool.read_batch(self.path, 10), [])

    def test_overlapping_writers_preserve_both_events_and_latest_gap(self):
        self.enqueue()
        first_event = self.take_event()
        self.enqueue()
        second_event = self.take_event()
        later = (NOW + timedelta(seconds=1)).isoformat()
        earlier = NOW.isoformat()
        with (
            spool.open_writer(self.path) as first_writer,
            spool.open_writer(self.path) as second_writer,
        ):
            spool.write_batch(
                second_writer, [spool.encode_event(second_event)], later, later
            )
            spool.write_batch(
                first_writer, [spool.encode_event(first_event)], earlier, earlier
            )
        self.assertEqual(spool.read_batch(self.path, 10), [second_event, first_event])
        self.assertEqual(
            spool.read_health(self.path)["last_gap_at"], NOW + timedelta(seconds=1)
        )
        self.assertEqual(
            spool.read_health(self.path)["heartbeat_at"], NOW + timedelta(seconds=1)
        )


class RequestAccessLoggerTests(SimpleTestCase):
    def test_gunicorn_leaves_all_capture_to_the_asgi_middleware(self):
        with patch("gunicorn.glogging.logging.getLogger", side_effect=logging.Logger):
            logger = PrivateAccessLogger(Config())
        self.assertFalse(logger.access_log_enabled)
        with patch("gunicorn.glogging.Logger.access") as access:
            logger.access(None, None, {}, timedelta())
        access.assert_not_called()
