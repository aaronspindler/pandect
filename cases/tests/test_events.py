import asyncio
import json
from contextlib import asynccontextmanager

from allauth.account.models import EmailAddress
from asgiref.sync import sync_to_async
from asgiref.testing import ApplicationCommunicator
from django.conf import settings
from django.contrib.sessions.models import Session
from django.db import transaction
from django.test import TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from cases.events import CaseEvents
from cases.models import Case, CaseMembership
from config.request_capacity import RequestCapacity
from core.tests.testing import EvidenceViewTestMixin
from people.models import Person


class CaseEventTests(EvidenceViewTestMixin, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.setUpTestData()
        self.sessions = {}
        for role in self.users:
            self.login(role)
            self.sessions[role] = self.client.session.session_key
            self.client.cookies.clear()
        self.service = CaseEvents()

    def request(self, role="viewer", *, case=None, path=None, headers=()):
        cookie = f"{settings.SESSION_COOKIE_NAME}={self.sessions.get(role, '')}"
        return ApplicationCommunicator(
            self.service,
            {
                "type": "http",
                "path": path or reverse("case_events", args=[(case or self.case).pk]),
                "method": "GET",
                "headers": [
                    (b"host", b"testserver"),
                    (b"cookie", cookie.encode()),
                    *headers,
                ],
            },
        )

    async def open_stream(self, role="viewer", *, case=None):
        stream = self.request(role, case=case)
        response = await stream.receive_output()
        self.assertEqual(response["status"], 200)
        headers = dict(response["headers"])
        self.assertEqual(headers[b"content-type"], b"text/event-stream")
        self.assertIn(b"no-store", headers[b"cache-control"])
        self.assertIn(b": connected", (await stream.receive_output())["body"])
        return stream

    async def assert_access_lost(self, stream):
        # No later case write or heartbeat should be needed to remove access.
        message = await stream.receive_output(timeout=3)
        self.assertEqual(message["body"], b"event: access-lost\ndata: {}\n\n")
        self.assertFalse(message.get("more_body"))
        await stream.wait()

    @asynccontextmanager
    async def listening(self):
        lifespan = ApplicationCommunicator(self.service, {"type": "lifespan"})
        await lifespan.send_input({"type": "lifespan.startup"})
        await lifespan.receive_output()
        try:
            async with asyncio.timeout(5):
                while not self.service.listening:
                    await asyncio.sleep(0.01)
            yield
        finally:
            await lifespan.send_input({"type": "lifespan.shutdown"})
            await lifespan.receive_output()
            await lifespan.wait()

    async def test_committed_changes_only_and_listener_readiness(self):
        async with self.listening():
            health = self.request(path="/events/health/")
            self.assertEqual((await health.receive_output())["status"], 200)
            body = json.loads((await health.receive_output())["body"])
            self.assertEqual(body, {"status": "ok"})
            stream = await self.open_stream()

            @sync_to_async
            def discarded_or_unrelated():
                with transaction.atomic():
                    Person.objects.create(case=self.case, first_name="Discarded")
                    CaseMembership.objects.filter(case=self.case).delete()
                    transaction.set_rollback(True)
                Person.objects.create(case=self.other_case, first_name="Other case")

            await discarded_or_unrelated()
            self.assertTrue(await stream.receive_nothing(timeout=0.1))
            await Person.objects.acreate(case=self.case, first_name="Private name")
            self.assertEqual(
                (await stream.receive_output())["body"], b"event: change\ndata: {}\n\n"
            )
            await CaseMembership.objects.filter(
                case=self.case, user=self.users["viewer"]
            ).adelete()
            await self.assert_access_lost(stream)
            self.assertFalse(self.service.subscribers)

    async def test_authentication_scope_and_an_open_session_ending(self):
        self.service.listening = True
        for role in ("viewer", "editor", "owner"):
            stream = await self.open_stream(role)
            await stream.send_input({"type": "http.disconnect"})
            await stream.wait()
        for stream in (
            self.request("outsider"),
            self.request("anonymous"),
            self.request(case=self.other_case),
        ):
            self.assertEqual((await stream.receive_output())["status"], 404)
        cross_origin = self.request(headers=[(b"origin", b"https://other.example")])
        self.assertEqual((await cross_origin.receive_output())["status"], 403)
        await EmailAddress.objects.filter(user=self.users["owner"]).aupdate(
            verified=False
        )
        self.assertEqual((await self.request("owner").receive_output())["status"], 404)
        stream = await self.open_stream()
        await Session.objects.filter(session_key=self.sessions["viewer"]).adelete()
        for wake in self.service.subscribers[str(self.case.pk)]:
            wake.set()
        self.assertIn(b"event: access-lost", (await stream.receive_output())["body"])
        await stream.wait()

    async def test_stream_capacity_released_on_disconnect(self):
        self.service.listening = True
        self.service.capacity = RequestCapacity(1, user=4, case=16)
        stream = await self.open_stream()
        self.assertEqual((await self.request().receive_output())["status"], 503)
        await stream.send_input({"type": "http.disconnect"})
        await stream.wait()
        another = await self.open_stream()
        await another.send_input({"type": "http.disconnect"})
        await another.wait()

    async def test_user_and_case_limits_preserve_unrelated_stream_capacity(self):
        self.service.listening = True
        self.service.capacity = RequestCapacity(4, user=1, case=2)
        viewer = await self.open_stream()
        self.assertEqual((await self.request().receive_output())["status"], 429)
        editor = await self.open_stream("editor")
        self.assertEqual((await self.request("owner").receive_output())["status"], 429)
        unrelated = await self.open_stream("outsider", case=self.other_case)
        for stream in (viewer, editor, unrelated):
            await stream.send_input({"type": "http.disconnect"})
            await stream.wait()
        self.assertEqual(self.service.capacity.active, 0)
        self.assertFalse(self.service.capacity.counts)

    async def test_role_change_closes_an_authorized_stream(self):
        async with self.listening():
            stream = await self.open_stream("editor")
            await CaseMembership.objects.filter(
                case=self.case, user=self.users["editor"]
            ).aupdate(role="viewer")
            await self.assert_access_lost(stream)
            replacement = await self.open_stream("editor")
            await replacement.send_input({"type": "http.disconnect"})
            await replacement.wait()

    async def test_case_access_changes_close_only_the_affected_streams(self):
        async with self.listening():
            owner = await self.open_stream("owner")
            other = await self.open_stream("outsider", case=self.other_case)
            await Case.objects.filter(pk=self.case.pk).aupdate(
                deletion_requested_at=timezone.now()
            )
            await self.assert_access_lost(owner)
            self.assertTrue(await other.receive_nothing(timeout=0.1))
            await Case.objects.filter(pk=self.other_case.pk).aupdate(
                owner_id=self.users["owner"].pk
            )
            await self.assert_access_lost(other)
            current = await self.open_stream("owner", case=self.other_case)
            await Case.objects.filter(pk=self.other_case.pk).adelete()
            await self.assert_access_lost(current)
