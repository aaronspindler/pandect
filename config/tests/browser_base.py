"""Playwright lifecycle and helpers for explicit investigator browser suites."""

import os
import re
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Condition

from allauth.account.models import EmailAddress
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.core.servers.basehttp import ThreadedWSGIServer
from django.db import connections
from django.test import Client, override_settings
from django.test.testcases import LiveServerThread
from django.urls import reverse
from playwright.sync_api import expect, sync_playwright

from cases.models import Case
from config.tests.browser_artifacts import (
    artifact_directory,
    capture_browser_failure,
    capture_png,
)
from text.models import TextEvidence


class _DrainableBrowserServer(ThreadedWSGIServer):
    def __init__(self, *args, **kwargs):
        self.connection_state = Condition()
        self.active_connections = 0
        self.draining = False
        super().__init__(*args, **kwargs)

    def process_request_thread(self, request, client_address):
        with self.connection_state:
            if self.draining:
                self.shutdown_request(request)
                return
            self.active_connections += 1
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self.connection_state:
                self.active_connections -= 1
                self.connection_state.notify_all()

    @contextmanager
    def drained_connections(self):
        # Closing the browser can cancel fetches while the server still owns
        # their database locks. Keep new handlers out until the flush finishes.
        try:
            with self.connection_state:
                self.draining = True
                drained = self.connection_state.wait_for(
                    lambda: self.active_connections == 0, timeout=15
                )
            if not drained:
                raise TimeoutError("Browser server connections did not drain.")
            yield
        finally:
            with self.connection_state:
                self.draining = False


class DrainableBrowserLiveServerThread(LiveServerThread):
    server_class = _DrainableBrowserServer


class BrowserLiveServerTestCase(StaticLiveServerTestCase):
    server_thread_class = DrainableBrowserLiveServerThread

    @staticmethod
    def use_activity_polling(context):
        # This fixture runs on WSGI. The Compose probe exercises the ASGI stream.
        context.add_init_script("window.EventSource = undefined;")

    def _fixture_teardown(self):
        with self.server_thread.httpd.drained_connections():
            super()._fixture_teardown()


@override_settings(
    SESSION_COOKIE_SECURE=False,
    CSRF_COOKIE_SECURE=False,
    ACCOUNT_RATE_LIMITS=False,
    MAILERS={"default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}},
)
class BrowserTestCase(BrowserLiveServerTestCase):
    artifact_subdirectory = "browser"
    password = "synthetic-browser-correct-horse-742!"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.engines = tuple(
            engine.strip()
            for engine in os.environ.get(
                "PANDECT_BROWSER_ENGINES", "chromium,webkit"
            ).split(",")
            if engine.strip()
        )
        if not cls.engines or set(cls.engines) - {"chromium", "webkit"}:
            raise ValueError(
                "PANDECT_BROWSER_ENGINES must contain chromium and/or webkit."
            )

    def setUp(self):
        super().setUp()
        # Playwright's sync API runs an event loop on the calling thread. Start
        # it only after fixtures, stop it before Django teardown, and execute
        # in-journey ORM assertions in a synchronous worker. Django's async
        # safety checks remain enabled in both the tests and application.
        self.playwright = None
        self.browsers = {}
        self.browser_context_number = 0
        self.database_worker = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(self.database_worker.shutdown)
        self.media_directory = tempfile.TemporaryDirectory(
            prefix=f"pandect-{self.artifact_subdirectory}-"
        )
        self.addCleanup(self.media_directory.cleanup)
        self.enterContext(override_settings(MEDIA_ROOT=self.media_directory.name))
        self.artifacts = artifact_directory(self.artifact_subdirectory)

    def make_user(self, username):
        user = get_user_model().objects.create_user(
            username=username,
            email=f"{username}@example.com",
            password=self.password,
        )
        EmailAddress.objects.create(
            user=user, email=user.email, primary=True, verified=True
        )
        return user

    def url(self, name, **kwargs):
        return self.live_server_url + reverse(name, kwargs=kwargs)

    def db(self, operation, *args, **kwargs):
        def run():
            try:
                return operation(*args, **kwargs)
            finally:
                connections.close_all()

        return self.database_worker.submit(run).result()

    @contextmanager
    def browser_page(self, engine, *, use_event_source=False, **options):
        outermost = self.playwright is None
        if outermost:
            self.playwright = sync_playwright().start()
        context = None
        self.browser_context_number += 1
        context_number = self.browser_context_number
        try:
            if engine not in self.browsers:
                self.browsers[engine] = getattr(self.playwright, engine).launch()
            context = self.browsers[engine].new_context(
                viewport={"width": 1440, "height": 900},
                locale="en-US",
                timezone_id=options.pop("timezone_id", "UTC"),
                color_scheme="light",
                accept_downloads=True,
                **options,
            )
            if not use_event_source:
                self.use_activity_polling(context)
            page = context.new_page()
            page.set_default_timeout(15000)
            script_errors = []
            page.on("pageerror", lambda error: script_errors.append(str(error)))
            failure = self.artifacts / (
                f"{engine}-failure-{self._testMethodName}-context-{context_number}.png"
            )
            with capture_browser_failure(page, failure):
                yield context, page
                self.assertEqual(script_errors, [], "Unexpected browser script errors")
        finally:
            try:
                if context is not None:
                    context.close()
            finally:
                if outermost:
                    try:
                        for browser in self.browsers.values():
                            browser.close()
                    finally:
                        self.playwright.stop()
                        self.playwright = None
                        self.browsers = {}

    def sign_in(self, page, user=None):
        user = user or self.owner
        page.goto(self.url("account_login"))
        page.locator("input[name='login']").fill(user.email)
        page.locator("input[name='password']").fill(self.password)
        page.get_by_role("button", name=re.compile(r"^sign in$", re.I)).click()
        expect(
            page.get_by_role("heading", name="All cases", exact=True)
        ).to_be_visible()
        # The heading can render before the deferred collection script binds inputs.
        page.wait_for_load_state("domcontentloaded")

    def authenticate(self, page, user=None):
        """Start a journey with an established browser session."""
        user = user or self.owner

        def session_cookie():
            client = Client()
            client.force_login(user)
            return client.cookies[settings.SESSION_COOKIE_NAME].value

        # Mirror the cookie set by timezone.js during sign-in.
        device_timezone = page.evaluate(
            "Intl.DateTimeFormat().resolvedOptions().timeZone"
        )
        page.context.add_cookies(
            [
                {
                    "name": settings.SESSION_COOKIE_NAME,
                    "value": self.db(session_cookie),
                    "url": self.live_server_url,
                },
                {
                    "name": "pandect_timezone",
                    "value": device_timezone,
                    "url": self.live_server_url,
                },
            ]
        )

    def open_evidence_panel(self, page, name):
        """Open the record's native Info or More panel using the keyboard."""
        # Redirects can reveal Info from the URL hash during page initialization.
        page.wait_for_load_state("load")
        other_name = "more" if name == "info" else "info"
        other = page.locator(f".evidence-{other_name}")
        if other.count() and other.get_attribute("open") is not None:
            other.locator(":scope > summary").press("Enter")
        panel = page.locator(f".evidence-{name}")
        if panel.get_attribute("open") is None:
            summary = panel.locator(":scope > summary")
            summary.focus()
            summary.press("Enter")
        return panel

    def assert_viewport_reflow(self, page, engine, name):
        """Check and capture each layout, leaving the viewport at 320 × 844."""
        for width, height in (
            (1440, 900),
            (1440, 1024),
            (768, 1024),
            (390, 844),
            (320, 844),
        ):
            page.set_viewport_size({"width": width, "height": height})
            self.assertLessEqual(
                page.evaluate("document.documentElement.scrollWidth"), width + 1
            )
            self.capture(page, engine, f"{name}-{width}x{height}")

    def capture(self, page, engine, name):
        logo = page.locator(".wordmark picture img")
        if logo.count() and logo.is_visible():
            expected_source = logo.evaluate(
                """img => new URL(
                  matchMedia('(prefers-color-scheme: dark)').matches
                    ? img.previousElementSibling.srcset : img.src,
                  document.baseURI).href"""
            )
            expect(logo).to_have_js_property("currentSrc", expected_source)
            expect(logo).to_have_js_property("complete", True)
            expect(logo).not_to_have_js_property("naturalWidth", 0)
        capture_png(
            page,
            path=str(self.artifacts / f"{engine}-{name}.png"),
            animations="disabled",
        )


class CaseBrowserTestCase(BrowserTestCase):
    def setUp(self):
        super().setUp()
        self.owner = self.make_user("browser-owner")
        self.case = Case.objects.create(
            owner=self.owner,
            name="Harbour records",
            description="Synthetic browser investigation; no real evidence.",
        )

    def make_text_record(self, title="Interview notes"):
        return TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            title=title,
            body=(
                "Synthetic source excerpt for interface validation.\n\n"
                "The harbour office was closed at 16:30. This statement "
                "is a synthetic observation, not a verified conclusion."
            ),
            source_description="Synthetic interview",
            description="Investigator context is separate from the original.",
        )

    def evidence_url(self, record, *, case=None):
        return self.url(
            "core:evidence:detail",
            case_id=(case or self.case).pk,
            kind="text",
            evidence_id=record.pk,
        )
