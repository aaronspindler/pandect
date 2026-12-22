"""Carry packet wording into a brief, then show only selected, reviewed exhibits."""

from urllib.parse import parse_qs, urlsplit

from django.test import TestCase, override_settings
from django.urls import reverse

from cases.models import BriefRevision, CaseMembership
from cases.tests import test_briefs
from cases.transfer_graph import capture
from cases.transfer_records import GraphError
from cases.transfer_validation import validated_instances
from core.tests.testing import EvidenceViewTestMixin
from phone.models import TextMessageEvidence
from text.models import TextEvidence


@override_settings(PANDECT_AIRGAP=True)
class BriefContextTests(EvidenceViewTestMixin, TestCase):
    act = test_briefs.CaseBriefTests.act
    link = test_briefs.CaseBriefTests.link

    def setUp(self):
        super().setUp()
        self.login("editor")
        self.message = TextMessageEvidence.objects.create(
            case=self.case,
            title="Private message",
            body="I met Avery at six.",
            sender=self.person,
            recipient=self.person,
            uploaded_by=self.case.owner,
        )
        self.text_source = TextEvidence.objects.create(
            case=self.case,
            title="Interview",
            body="I never said I saw the handover.",
            source="Supplier name",
            uploaded_by=self.case.owner,
        )
        self.third = self.text()
        self.refs = [
            f"text-message:{self.message.pk}",
            f"text:{self.text_source.pk}",
            f"text:{self.third.pk}",
        ]
        packet = self.client.post(self.url("packet"), {"source": self.refs})
        self.token = parse_qs(urlsplit(packet.url).query)["selection"][0]
        self.start = self.link("brief_new") + "?selection=" + self.token
        self.data = {
            "title": "Evening handoff",
            "cutoff": "2026-10-08",
            "conclusion": "Do not present this conclusion",
            "questions": "Unselected question",
        }
        for i, (kind, wording, excerpt) in enumerate(
            [
                ("support", "redacted", "I met [redacted] at six."),
                ("contrary", "quote", "I saw the handover."),
                ("unresolved", "paraphrase", "Unselected material"),
            ],
            1,
        ):
            self.data.update(test_briefs.CaseBriefTests.exhibit(i, kind))
            self.data[f"exhibit-{i}-wording"] = wording
            self.data[f"exhibit-{i}-excerpt"] = excerpt
        self.data["exhibit-1-date"] = ""

    def draft(self):
        state = self.client.get(self.start).context["state"]
        created = self.client.post(self.start, self.data | {"state": state})
        self.assertEqual(created.status_code, 302)
        return created.url

    def test_packet_handoff_uses_verified_order_and_no_context_in_url_or_export(self):
        data = self.data | {
            "exhibit-1-number": "2",
            "exhibit-2-number": "1",
            "exhibit-3-number": "3",
            "action": "preview",
            "selection": self.token,
        }
        review = self.url("packet_review")
        preview = self.client.post(review, data)
        data.update(
            action="brief", review=preview.context["review"], checked_context="on"
        )
        changed = self.client.post(
            review, data | {"exhibit-1-excerpt": "I [redacted] six."}
        )
        self.assertContains(changed, "The packet changed")
        page = self.client.post(review, data)
        self.assertContains(page, "Draft a case brief")
        self.assertFalse(BriefRevision.objects.exists())
        action = page.context["packet_target"]
        self.assertNotIn("Avery", action)
        self.assertNotIn("handover", action)
        rows = page.context["rows"]
        self.assertEqual(
            [r["ref"] for r in rows], [self.refs[1], self.refs[0], self.refs[2]]
        )
        payload = {**self.data, "state": page.context["state"]}
        for index, row in enumerate(rows, 1):
            for field in row["form"].visible_fields():
                payload[field.html_name] = field.value() or ""
            payload.pop(f"exhibit-{index}-include_checksum", None)
        created = self.client.post(action, payload)
        self.assertEqual(created.status_code, 302)
        self.assertEqual(
            [item["wording"] for item in BriefRevision.objects.get().exhibits],
            ["quote", "redacted", "paraphrase"],
        )
        self.assertEqual(self.act(created.url, "issue").status_code, 409)
        self.assertEqual(
            self.act(created.url, "issue", checked_context="on").status_code, 302
        )
        packet = self.act(created.url, "download")
        self.assertIn("Content-Disposition", packet)
        for label in (
            "Direct quotation",
            "Redacted passage",
            "Investigator paraphrase",
        ):
            self.assertContains(packet, label)
        for private in (
            "Avery",
            "never said",
            "Supplier name",
            "passage=",
            "Private message",
        ):
            self.assertNotContains(packet, private)

    def test_attribution_and_content_changes_block_stale_reviews(self):
        url = self.draft()
        page = self.client.get(url)
        self.assertContains(page, "never said")
        self.assertContains(page, str(self.message.sender))
        self.assertContains(page, "<del>Avery</del>", html=True)
        revision = BriefRevision.objects.get()
        self.assertNotIn("Avery", str(revision.exhibits))
        self.assertNotIn("never said", str(revision.exhibits))
        package, _ = capture(self.case)
        validated_instances(package)
        package["records"]["cases.briefrevision"][0]["exhibits"][0]["context_hash"] = (
            "wrong"
        )
        with self.assertRaises(GraphError):
            validated_instances(package)
        self.person.first_name = "New name"
        self.person.save(update_fields=["first_name"])
        stale = self.client.post(
            url,
            {
                "action": "issue",
                "checked_context": "on",
                "review": page.context["review"],
            },
        )
        self.assertEqual(stale.status_code, 409)
        self.assertNotContains(stale, "Disclosure preview", status_code=409)
        checked_link = page.context["quotations"][0][1]["url"]
        changed = self.client.get(checked_link)
        self.assertEqual(changed.status_code, 302)
        self.assertEqual(changed.url, url)
        TextEvidence.objects.filter(pk=self.text_source.pk).update(body="Other wording")
        self.assertEqual(
            self.client.get(self.link("brief_original", revision.pk, 2)).url, url
        )

    def test_walkthrough_selection_return_and_current_access(self):
        url = self.draft()
        revision = BriefRevision.objects.get()
        tour = reverse("cases:brief_walkthrough", args=[self.case.pk, revision.pk])
        query = {"show": ["1", "2"]}
        self.assertEqual(self.client.get(tour, query).status_code, 404)
        self.assertEqual(self.act(url, "issue", checked_context="on").status_code, 302)
        self.login("viewer")
        for invalid in ([], ["0"], ["3"], ["1", "1"], ["1", "4"], ["x"]):
            self.assertEqual(self.client.get(tour, {"show": invalid}).status_code, 400)
        for step in ("0", "3", "x"):
            self.assertEqual(
                self.client.get(tour, query | {"step": step}).status_code, 400
            )
        page = self.client.get(tour, query)
        self.assertContains(page, "I met [redacted] at six.")
        self.assertContains(page, "Unknown or disputed")
        for private in (
            self.case.name,
            "Case settings",
            "Search this case",
            "Avery",
            "Unselected material",
            "I saw the handover.",
            "Unselected question",
            "Private message",
            "Do not present this conclusion",
        ):
            self.assertNotContains(page, private)
        original = self.client.get(page.context["original"], follow=True)
        self.assertContains(original, "Back to walkthrough")
        self.assertContains(original, 'id="cited-passage"')
        back = original.context["citation_back_url"]
        self.assertTrue(back.endswith("#excerpt-1"))
        self.assertContains(self.client.get(back), "I met [redacted] at six.")
        second = self.client.get(tour, query | {"step": 2})
        self.assertContains(second, "Contrary material")
        self.assertContains(second, "I saw the handover.")
        self.assertNotContains(second, "never said")
        self.assertNotContains(second, "I met [redacted] at six.")
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        for path in (back, page.context["original"]):
            self.assertEqual(self.client.get(path).status_code, 404)
        self.login("editor")
        reviewed = self.client.get(url).context["quotations"][1][1]["url"]
        self.assertContains(
            self.client.get(reviewed, follow=True), "Back to case brief"
        )
        self.client.post(self.url("archive", self.text_source), {"confirm": "on"})
        self.assertRedirects(self.client.get(reviewed), url)
        expired = self.client.get(second.context["original"])
        self.assertEqual(expired.status_code, 409)
        self.assertNotContains(expired, "handover", status_code=409)
        blocked = self.client.get(back)
        self.assertEqual(blocked.status_code, 409)
        self.assertNotContains(blocked, "at six", status_code=409)
        self.assertEqual(self.act(url, "download").status_code, 409)
