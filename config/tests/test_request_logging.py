import asyncio
import logging
import re
from io import StringIO
from unittest.mock import patch
from uuid import UUID

from asgiref.sync import async_to_sync
from asgiref.testing import ApplicationCommunicator
from django.http import HttpResponse
from django.test import SimpleTestCase, override_settings
from django.urls import path

from config.asgi import application


def example_view(request, token):
    logging.getLogger("pandect.testing").info("event=synthetic_view")
    response = HttpResponse(b"ok")
    response["Location"] = f"/download/{token}/"
    return response


def failing_view(request, token):
    raise ValueError(f"{token}: synthetic-private-exception")


urlpatterns = [
    path("example/<str:token>/", example_view, name="example_view"),
    path("failure/<str:token>/", failing_view, name="failing_view"),
]


async def asgi_request(target):
    stream = ApplicationCommunicator(
        application,
        {
            "type": "http",
            "method": "GET",
            "path": target,
            "query_string": b"q=synthetic-private-query",
            "headers": [
                (b"host", b"testserver"),
                (b"cookie", b"example=synthetic-private-cookie"),
            ],
            "client": ("192.0.2.10", 1234),
        },
    )
    await stream.send_input({"type": "http.request"})
    await stream.wait()


@override_settings(ROOT_URLCONF=__name__)
class RequestLoggingTests(SimpleTestCase):
    def setUp(self):
        self.console = StringIO()
        self.enterContext(
            patch.object(
                logging.getLogger("pandect").handlers[0], "stream", self.console
            )
        )

    def test_wsgi_dispatch_correlates_application_and_request_records(self):
        response = self.client.get("/example/synthetic-private-target/?q=private")
        self.assertEqual(response.status_code, 200)
        lines = self.console.getvalue().splitlines()
        self.assertEqual(len(lines), 2)
        identifiers = [UUID(re.search(r"request_id=(\S+)", line)[1]) for line in lines]
        self.assertEqual(identifiers[0], identifiers[1])
        self.assertIn("event=synthetic_view", lines[0])
        self.assertIn(
            "method=GET route=example_view status=200 outcome=prepared", lines[1]
        )
        self.assertNotIn("synthetic-private-target", self.console.getvalue())

    def test_asgi_request_ids_isolate_concurrent_requests_and_sanitize_errors(self):
        async def run():
            await asyncio.gather(
                asgi_request("/example/synthetic-private-success/"),
                asgi_request("/failure/synthetic-private-failure/"),
            )

        async_to_sync(run)()
        output = self.console.getvalue()
        self.assertNotIn("synthetic-private-", output)
        self.assertNotIn("192.0.2.10", output)
        self.assertNotIn("Traceback", output)
        lines = output.splitlines()
        self.assertIn("route=example_view status=200", output)
        completed = next(
            line for line in lines if "route=example_view status=200" in line
        )
        failed = next(
            line
            for line in lines
            if "event=http_request" in line and "status=500" in line
        )
        exception = next(line for line in lines if "event=http_exception" in line)
        success_id = UUID(re.search(r"request_id=(\S+)", completed)[1])
        failure_id = UUID(re.search(r"request_id=(\S+)", failed)[1])
        self.assertNotEqual(success_id, failure_id)
        self.assertIn(f"request_id={failure_id}", exception)
        self.assertIn("exception_type=ValueError", exception)
        self.assertIn("route=failing_view", exception)
        self.assertIn("outcome=complete", completed)
        self.assertIn("response_bytes=2", completed)

    def test_asgi_logs_open_and_interrupted_event_stream(self):
        clock = [10.0]

        async def delayed_console(function, *args, **kwargs):
            if "outcome" in kwargs:
                clock[0] += 2.0
            return function(*args, **kwargs)

        async def incomplete_stream(scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok", "more_body": True})
            clock[0] += 0.25

        with (
            patch("config.asgi.case_events", incomplete_stream),
            patch("config.asgi.write_http_log", delayed_console),
            patch("config.request_logging.monotonic", lambda: clock[0]),
        ):
            async_to_sync(asgi_request)("/events/cases/synthetic-private-target/")
        lines = self.console.getvalue().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("event=http_stream_opened route=case_events", lines[0])
        self.assertIn("route=case_events status=200 outcome=interrupted", lines[1])
        self.assertIn("elapsed_ms=250", lines[1])
        self.assertIn("response_bytes=2", lines[1])
        self.assertNotIn("synthetic-private-target", self.console.getvalue())

    def test_asgi_failure_timing_excludes_error_log_delay(self):
        clock = [10.0]

        async def delayed_console(function, *args, **kwargs):
            clock[0] += 2.0
            return function(*args, **kwargs)

        async def failed_stream(scope, receive, send):
            clock[0] += 0.25
            raise ValueError("synthetic-private-stream-error")

        with (
            patch("config.asgi.case_events", failed_stream),
            patch("config.asgi.write_http_log", delayed_console),
            patch("config.request_logging.monotonic", lambda: clock[0]),
            self.assertRaises(ValueError),
        ):
            async_to_sync(asgi_request)("/events/cases/synthetic-private-target/")
        output = self.console.getvalue()
        self.assertIn("event=http_application_error route=case_events", output)
        self.assertIn("exception_type=ValueError", output)
        self.assertIn("outcome=interrupted elapsed_ms=250", output)
        self.assertNotIn("synthetic-private-", output)
