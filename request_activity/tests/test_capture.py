import asyncio
import json
import logging
import os
from datetime import UTC, datetime, timedelta
from ipaddress import ip_network
from threading import Condition, Event
from unittest.mock import AsyncMock, Mock, patch

from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.urls import reverse
from gunicorn.asgi.parser import CallbackRequest, PythonProtocol
from gunicorn.asgi.protocol import ASGIProtocol
from gunicorn.config import Config

from config.asgi import dispatch
from config.privacy import PrivateAccessLogger
from marketing.views import PUBLIC_PAGES
from request_activity.capture import QUEUE_SIZE, RequestCapture
from request_activity.middleware import SCOPE_KEY, AuditRequest, RequestAuditMiddleware
from request_activity.store import Reader, StoreUnavailable, delete_event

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
        self.store = self.enterContext(
            patch("request_activity.capture.Writer")
        ).return_value
        self.logger = Mock()
        self.capture = RequestCapture(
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
        with self.capture.queue_changed:
            entry = self.capture.queue.popleft()
            self.capture.queue_bytes -= len(entry.payload)
        return json.loads(entry.payload)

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
        records = self.store.write.call_args.args[0]
        first, second, third = [e["details"]["headers"][-1][1] for e in records]
        self.assertEqual(first, "synthetic-value")
        self.assertTrue(second.startswith("hmac-v1:"))
        self.assertEqual(second, third)

    def test_full_memory_buffer_drops_without_io_or_logging_on_the_request(self):
        for _index in range(QUEUE_SIZE + 1):
            self.enqueue()
        self.store.write.assert_not_called()
        self.logger.assert_not_called()
        self.assertEqual(len(self.capture.queue), QUEUE_SIZE)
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
        with (
            patch("config.asgi.get_script_prefix", side_effect=ValueError("early")),
            patch.object(self.capture, "begin", AsyncMock()),
        ):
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
        self.assertEqual(len(self.store.write_gaps.call_args.args[0]), 2)

    @override_settings(SECRET_KEY="synthetic-stable-django-secret")
    def test_default_key_survives_replacement_and_explicit_key_keeps_identity(self):
        with patch.dict(os.environ, {}, clear=True):
            first = RequestCapture.from_environment(self.logger)
            replacement = RequestCapture.from_environment(self.logger)
        self.assertEqual(first.key, replacement.key)
        self.assertEqual(len(first.key), 32)
        self.assertNotEqual(first.key, b"synthetic-stable-django-secret")
        with patch.dict(os.environ, {"PANDECT_REQUEST_ACTIVITY_KEY": KEY.decode()}):
            self.assertEqual(RequestCapture.from_environment(self.logger).key, KEY)
        with patch.dict(os.environ, {"PANDECT_REQUEST_ACTIVITY_KEY": "short"}):
            with self.assertRaises(ValueError):
                RequestCapture.from_environment(self.logger)

    async def test_middleware_waits_for_the_admission_commit_before_dispatch(self):
        writing, committed = Event(), Event()
        dispatched = asyncio.Event()
        received = []

        def begin(events):
            received.extend(events)
            writing.set()
            committed.wait(2)

        self.store.begin.side_effect = begin

        async def app(scope, receive, send):
            dispatched.set()
            await send({"type": "http.response.start", "status": 204})
            await send({"type": "http.response.body", "body": b""})

        middleware = RequestAuditMiddleware(app)
        middleware.started, middleware.capture = True, self.capture
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [(b"authorization", b"Bearer synthetic-private")],
        }
        self.capture.start()
        try:
            task = asyncio.create_task(middleware(scope, None, AsyncMock()))
            self.assertTrue(await asyncio.to_thread(writing.wait, 1))
            self.assertFalse(dispatched.is_set())
            committed.set()
            await task
        finally:
            committed.set()
            await asyncio.to_thread(self.capture.stop)
        self.assertTrue(dispatched.is_set())
        [start] = received
        self.assertNotIn("synthetic-private", str(start))
        self.assertEqual(start["details"]["outcome"], "pending")
        self.assertIsNone(start["status"])
        [end] = self.store.write.call_args.args[0]
        self.assertEqual(end["event_id"], start["event_id"])
        self.assertEqual(end["status"], 204)
        self.assertEqual(end["details"]["outcome"], "complete")
        self.store.retire.assert_called_once()

    async def test_slow_admission_fails_open_and_closes_the_same_record(self):
        release = Event()

        def slow(events):
            release.wait(2)

        self.store.begin.side_effect = slow
        self.capture.start()
        event = {
            "event_id": "test",
            "occurred_at": NOW.isoformat(),
            "details": {"outcome": "pending"},
        }
        try:
            with patch("request_activity.capture.ADMISSION_TIMEOUT", 0.01):
                await asyncio.wait_for(self.capture.begin(event), 0.5)
            self.assertEqual(self.capture.dropped, 1)
            event["details"]["outcome"] = "complete"
            self.assertTrue(self.capture.enqueue(event))
        finally:
            release.set()
            await asyncio.to_thread(self.capture.stop)
        self.assertEqual(
            self.store.begin.call_args.args[0][0]["details"]["outcome"], "pending"
        )
        self.assertEqual(self.store.write.call_args.args[0], [event])
        self.store.write_gaps.assert_called()

    def test_writer_retries_a_failed_commit_with_the_same_immutable_snapshot(self):
        failed = Event()

        def write(events):
            if not failed.is_set():
                failed.set()
                raise StoreUnavailable("unavailable")

        self.store.write.side_effect = write
        self.enqueue()
        expected = json.loads(self.capture.queue[0].payload)
        self.capture.start()
        try:
            self.assertTrue(failed.wait(2))
            # Wake the retry immediately during orderly shutdown after recovery.
        finally:
            self.capture.stop()
        self.assertEqual(self.store.write.call_args_list[-1].args[0], [expected])
        self.assertEqual(self.store.write.call_count, 2)
        self.assertEqual(self.capture.queue_bytes, 0)
        self.store.close.assert_called_once()

    def test_backlog_age_starts_when_stream_completion_is_queued(self):
        started = (NOW - timedelta(hours=3)).isoformat()
        event = {"occurred_at": started, "details": {"outcome": "complete"}}
        self.assertTrue(self.capture.enqueue(event))
        entry = self.capture.queue[0]
        self.assertEqual(entry.queued_at, NOW.isoformat())
        self.assertEqual(json.loads(entry.payload)["occurred_at"], started)

    def test_monitoring_failure_does_not_block_postgresql_capture(self):
        self.store.heartbeat.side_effect = StoreUnavailable("monitor unavailable")
        self.enqueue()
        self.capture.start()
        self.capture.stop()
        self.store.write.assert_called_once()
        self.assertTrue(self.capture.monitor_unavailable)
        self.assertEqual(self.capture.dropped, 0)

    def test_shutdown_drains_completion_accepted_just_after_empty_snapshot(self):
        capture = self.capture
        event = {"details": {"outcome": "complete"}}

        class FinishAfterSnapshot(Condition):
            exits = 0

            def __exit__(self, *args):
                super().__exit__(*args)
                self.exits += 1
                # The writer releases the condition after taking a batch and
                # again after reading the queue size for its heartbeat.
                if self.exits == 2:
                    capture.enqueue(event)
                    capture.stop_requested.set()

        capture.queue_changed = FinishAfterSnapshot()
        self.store.retire.side_effect = lambda producer: (
            self.store.write.assert_called_once_with([event])
        )
        capture._write()
        self.store.retire.assert_called_once()
        self.assertFalse(capture.queue)

    def test_shutdown_flushes_gaps_observed_while_an_earlier_write_retries(self):
        later = NOW + timedelta(seconds=5)
        first = (NOW.isoformat(), NOW.isoformat())
        second = (later.isoformat(), later.isoformat())
        saved = []

        def write_gaps(gaps):
            if self.store.write_gaps.call_count == 1:
                self.enqueue()
                self.capture.now = lambda: later
                self.capture.note_gap()
                self.capture.stop_requested.set()
                raise StoreUnavailable("synthetic failed gap write")
            saved.extend(gaps)

        self.capture.note_gap()
        self.store.write_gaps.side_effect = write_gaps
        self.store.retire.side_effect = lambda producer: self.assertEqual(
            saved, [first, second]
        )
        self.capture._write()
        self.store.retire.assert_called_once()
        self.assertFalse(self.capture.gaps)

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


class PostgreSQLAdmissionTests(TransactionTestCase):
    @override_settings(PANDECT_REQUEST_ACTIVITY_ENABLED=True)
    async def test_an_independent_reader_sees_a_committed_request_before_dispatch(self):
        def read(event_id):
            with Reader() as reader:
                return reader.get(event_id)

        async def app(scope, receive, send):
            event_id = scope[SCOPE_KEY].event_id
            observed.append(event_id)
            row = await asyncio.to_thread(read, event_id)
            self.assertEqual(row.details["outcome"], "pending")
            self.assertIsNone(row.status)
            self.assertNotIn("private-marker", str(row.details))
            await send({"type": "http.response.start", "status": 202})
            await send({"type": "http.response.body", "body": b""})

        observed = []
        middleware = RequestAuditMiddleware(app)
        # Use only the default PostgreSQL test database, including parallel clones.
        isolated = {
            f"PANDECT_REQUEST_ACTIVITY_{suffix}": ""
            for suffix in (
                "DSN",
                "WRITER_DSN",
                "READER_DSN",
                "DELETION_DSN",
                "MIGRATION_DSN",
            )
        }
        with patch.dict(os.environ, isolated):
            try:
                await middleware(
                    {
                        "type": "http",
                        "method": "GET",
                        "path": "/",
                        "headers": [(b"authorization", b"Bearer private-marker")],
                    },
                    None,
                    AsyncMock(),
                )
            finally:
                await asyncio.to_thread(middleware.stop)
            row = await asyncio.to_thread(read, observed[0])
            self.assertEqual(row.details["outcome"], "complete")
            self.assertEqual(row.status, 202)
            self.assertEqual(row.details["body"]["state"], "unread")
            await asyncio.to_thread(delete_event, observed[0])


class RequestAccessLoggerTests(SimpleTestCase):
    def test_gunicorn_leaves_all_capture_to_the_asgi_middleware(self):
        with patch("gunicorn.glogging.logging.getLogger", side_effect=logging.Logger):
            logger = PrivateAccessLogger(Config())
        self.assertFalse(logger.access_log_enabled)
        with patch("gunicorn.glogging.Logger.access") as access:
            logger.access(None, None, {}, timedelta())
        access.assert_not_called()
