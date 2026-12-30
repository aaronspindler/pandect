"""One organizer recording, a confusing title and the existing offline note path."""

from datetime import timedelta
from hashlib import sha256
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from cases.models import CaseMembership
from cases.transfer_graph import capture
from cases.transfer_validation import validate
from core.models import ImportantItem, ImportantNote
from core.tests.testing import EvidenceViewTestMixin
from socialmedia.models import PublicCapture
from socialmedia.tests.recording_links import (
    CUE,
    EVENT,
    OBSERVED,
    ORGANIZER,
    OTHER,
    SUPPLIED,
    UPLOAD,
    exercise,
    trial_page,
)
from text.models import TextEvidence


class RecordingLinkTrialTests(SimpleTestCase):
    def test_search_recovers_the_same_link_only_with_a_late_enough_window(self):
        self.assertLess(EVENT, UPLOAD)
        self.assertLess(UPLOAD, ORGANIZER.published)
        self.assertLess(ORGANIZER.published, OBSERVED)
        self.assertEqual(CUE, 12 * 60 + 40)
        self.assertEqual(
            SUPPLIED, f"https://media.example.test/watch?v={ORGANIZER.ref}&t=760s"
        )
        self.assertEqual(OTHER.title, ORGANIZER.title)
        self.assertNotEqual(OTHER.channel, ORGANIZER.channel)
        self.assertEqual(trial_page(until=EVENT + timedelta(hours=4)), ("", (OTHER,)))
        issue, rows = trial_page()
        self.assertFalse(issue)
        self.assertEqual(rows, (OTHER, ORGANIZER))
        self.assertNotEqual(OTHER.ref, ORGANIZER.ref)

    def test_expired_incomplete_or_unavailable_pages_expose_no_leads(self):
        self.assertEqual(trial_page(rows=()), ("No results in this window", ()))
        for age in (-1, 30, 45):
            self.assertEqual(
                trial_page(now=OBSERVED + timedelta(days=age)),
                ("Unusable observation time", ()),
            )
        for failure in ("Quota exhausted", "Request timed out"):
            self.assertEqual(trial_page(failure=failure), (failure, ()))
        for row in (
            None,
            ORGANIZER._replace(channel=""),
            ORGANIZER._replace(published="unknown"),
        ):
            self.assertEqual(trial_page(rows=(OTHER, row)), ("Incomplete page", ()))

    def test_only_local_disclosures_and_no_playback_for_unavailable_sources(self):
        with patch("socket.getaddrinfo", side_effect=AssertionError("DNS")):
            page = exercise()
        self.assertIn("default-src 'none'", page)
        self.assertNotRegex(
            page,
            r"(?i)<(?:iframe|audio|video|img|script|object|form|link)\b|\b(?:src|href)=",
        )
        self.assertEqual(page.count("The title slide reads"), 2)
        for reason in ("Private", "Removed"):
            page = exercise(availability=reason)
            self.assertIn(reason, page)
            self.assertNotIn("The title slide reads", page)
            self.assertNotIn("Review key", page)
            self.assertNotIn('id="lead-EA17"', page)

    def test_discarded_page_never_removes_the_independent_supplied_link(self):
        for controls in (
            {"now": OBSERVED + timedelta(days=30)},
            {"failure": "Quota exhausted"},
            {"failure": "Request timed out"},
        ):
            with self.subTest(controls=controls):
                page = exercise(**controls)
                self.assertIn("media.example.test/watch?v=EA17&amp;t=760s", page)
                self.assertIn("The title slide reads", page)
                self.assertNotIn("West Kayak", page)
                self.assertNotIn("26 April 2027", page)
                self.assertNotIn("Review key", page)


@override_settings(PANDECT_AIRGAP=True)
class RecordingNoteTests(EvidenceViewTestMixin, TestCase):
    def test_a_supplied_link_stays_separate_from_the_notice_and_its_author(self):
        self.case.external_ai_enabled = False
        self.case.save(update_fields=["external_ai_enabled"])
        self.login("editor")
        create = self.url("create") + "?kind=text&public_source=manual"
        notice = self.payload(
            title="Revised public program",
            body="Quay lights, 17 April 2027 at 20:00 EDT. Assembly hall. EA-417.",
            source_url="https://east.example.test/program",
            claimed_author="East Arts",
            published_at="2027-04-10T16:00",
            collected_at="2027-04-11T15:00",
            permission="on",
        )
        with (
            patch("requests.Session.send", side_effect=AssertionError("Network")),
            patch("socket.getaddrinfo", side_effect=AssertionError("DNS")),
        ):
            only_link = notice | {"body": SUPPLIED, "source_url": SUPPLIED}
            self.assertEqual(self.client.post(create, only_link).status_code, 400)
            self.assertFalse(PublicCapture.objects.exists())
            self.assertFalse(TextEvidence.objects.exists())
            self.assertEqual(self.client.post(create, notice).status_code, 302)
            source = PublicCapture.objects.get()
            mark = reverse(
                "core:important:mark_evidence",
                args=[self.case.pk, "text", source.text_id],
            )
            self.assertEqual(
                self.client.post(mark, {"action": "mark"}).status_code, 302
            )
            item = ImportantItem.objects.get(evidence_id=source.text_id)
            url = reverse("core:important:notes", args=[self.case.pk, item.pk])
            note = f"At 12:40 I saw Night ferries. Supplied lead {SUPPLIED}"
            self.assertEqual(self.client.post(url, {"body": note}).status_code, 302)
            self.login("viewer")
            page = self.client.get(url)
            self.assertContains(page, "EA17&amp;t=760s")
            self.assertNotContains(page, 'href="https://media.example.test')
            self.assertEqual(self.client.post(url, {"body": note}).status_code, 403)
            self.login("outsider")
            self.assertEqual(self.client.get(url).status_code, 404)
            self.login("editor")
            CaseMembership.objects.filter(
                case=self.case, user=self.users["editor"]
            ).delete()
            self.assertEqual(self.client.post(url, {"body": note}).status_code, 404)
            self.assertEqual(self.client.get(url).status_code, 404)
        saved = ImportantNote.objects.get()
        self.assertEqual(saved.author, self.users["editor"])
        self.assertEqual(saved.body, note)
        self.assertIsNotNone(saved.created_at)
        graph, _ = capture(self.case)
        validate(graph)
        records = graph["records"]
        self.assertEqual(records["core.importantnote"][0]["body"], note)
        self.assertEqual(
            records["socialmedia.publiccapture"][0]["source_url"], notice["source_url"]
        )
        self.assertNotIn("West Kayak", str(records))
        source.refresh_from_db()
        self.assertEqual(source.claimed_author, "East Arts")
        self.assertEqual(source.source_url, notice["source_url"])
        self.assertEqual(
            TextEvidence.objects.get().sha256,
            sha256(notice["body"].encode()).hexdigest(),
        )
