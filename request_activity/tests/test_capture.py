import json
import logging
import os
import sqlite3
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

from config.privacy import PrivateAccessLogger
from marketing.views import PUBLIC_PAGES
from request_activity import spool
from request_activity.capture import QUEUE_SIZE, RequestCapture
from request_activity.middleware import AuditRequest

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
