"""Synthetic case disclosures, concurrency and retained references."""

from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse

from cases.deletion import case_deletion_review
from cases.models import BriefRevision, CaseMembership
from cases.transfer_graph import capture
from cases.transfer_records import GraphError
from cases.transfer_validation import validated_instances
from core.case_search.tests.fixtures import CONFIG
from core.templatetags.evidence_links import brief_source_url
from core.tests.testing import EvidenceViewTestMixin
from text.models import TextEvidence
from ui.navigation import call_attachment_url


class CaseBriefTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.login("editor")
        self.first = self.text()
        self.other = self.text()
        self.index = self.link("briefs")
        self.payload = {
            "title": "Gate review",
            "conclusion": "The accounts conflict.",
            "questions": "Who opened the gate?",
            "cutoff": "2026-10-07",
            **self.exhibit(1, "support"),
            **self.exhibit(2, "contrary"),
        }
        response = self.client.post(
            self.url("packet"),
            {"source": [f"text:{item.pk}" for item in (self.first, self.other)]},
        )
        token = parse_qs(urlsplit(response.url).query)["selection"][0]
        self.start = self.link("brief_new") + "?selection=" + token
        self.assertContains(
            self.client.get(response.url), "Use selected originals in a case brief"
        )

    @staticmethod
    def exhibit(slot, kind):
        return {
            f"exhibit-{slot}-{key}": value
            for key, value in {
                "title": f"Exhibit {slot}",
                "kind": kind,
                "date": "2026-10-06",
                "citation": f"Line {slot}",
                "excerpt": "Entry [name withheld] <gate>",
            }.items()
        }

    def link(self, name, *args):
        return reverse("cases:" + name, args=[self.case.pk, *args])

    def save(self, url=None, **changes):
        url = url or self.start
        state = self.client.get(url).context["state"]
        response = self.client.post(url, self.payload | {"state": state} | changes)
        self.assertEqual(response.status_code, 302)
        return response.url

    def act(self, url, action, **extra):
        return self.client.post(
            url,
            {"action": action, "review": self.client.get(url).context["review"]}
            | extra,
        )

    def test_issue_and_revise_preserves_authorship_and_reviewed_redaction(self):
        url = self.save()
        first = BriefRevision.objects.get()
        self.assertEqual(first.author, self.users["editor"])
        self.assertContains(self.client.get(self.index), "Gate review")
        self.assertEqual(self.act(url, "download").status_code, 409)
        self.assertEqual(self.act(url, "issue", review="stale").status_code, 409)
        self.login("owner")
        self.assertEqual(self.act(url, "issue").status_code, 302)
        first.refresh_from_db()
        self.assertEqual(first.reviewed_by, self.users["owner"])
        self.assertIsNotNone(first.reviewed_at)
        updated = self.save(
            self.link("brief_edit", first.pk), conclusion="A different account."
        )
        second = BriefRevision.objects.get(number=2)
        self.assertEqual(second.brief_id, first.brief_id)
        self.assertIsNone(second.reviewed_at)
        self.assertEqual(second.author, self.users["owner"])
        self.assertContains(self.client.get(updated), url)
        self.assertEqual(self.act(updated, "issue").status_code, 302)
        old = self.act(url, "download", conclusion="Forged replacement")
        self.assertIn("attachment", old["Content-Disposition"])
        for phrase in (
            "Investigator interpretation",
            "The accounts conflict.",
            "Who opened the gate?",
            "Evidence cutoff",
            "Supporting material",
            "Contrary material",
            "[name withheld] &lt;gate&gt;",
            "Line 2",
        ):
            self.assertContains(old, phrase)
        for hidden in (
            "Forged replacement",
            "A different account.",
            self.first.title,
            "Original café",
            str(self.first.pk),
            self.first.sha256,
            "editor@example.test",
        ):
            self.assertNotContains(old, hidden)
        self.assertContains(self.act(updated, "download"), "A different account.")
        self.assertEqual(
            self.client.get(self.link("brief_original", first.pk, 1)).url.split("?")[0],
            self.url("detail", self.first),
        )
        first.title = "Overwrite"
        with self.assertRaises(ValidationError):
            first.save()

    def test_new_draft_retry_preserves_the_first_version_and_selection_order(self):
        state = self.client.get(self.start).context["state"]
        data = self.payload | {"state": state}
        self.assertEqual(self.client.post(self.start, data).status_code, 302)
        self.assertEqual(self.client.post(self.start, data).status_code, 409)
        self.assertEqual(BriefRevision.objects.count(), 1)
        self.assertEqual(
            self.client.post(self.start, data | {"state": "altered"}).status_code, 404
        )
        selected = self.client.get(self.index + f"?kind=text&original={self.first.pk}")
        revision = BriefRevision.objects.get()
        updated = (
            self.link("brief_edit", revision.pk)
            + "?selection="
            + selected.context["selection"]
        )
        self.assertEqual(len(self.client.get(updated).context["rows"]), 2)

    def test_open_editor_cannot_overwrite_a_review_or_a_concurrent_draft(self):
        url = self.save()
        revision = BriefRevision.objects.get()
        edit = self.link("brief_edit", revision.pk)
        state = self.client.get(edit).context["state"]
        self.login("owner")
        self.act(url, "issue")
        self.login("editor")
        stale = self.client.post(
            edit, self.payload | {"state": state, "questions": "Unsaved wording"}
        )
        self.assertContains(stale, "Unsaved wording", status_code=409)
        state = self.client.get(edit).context["state"]
        self.login("owner")
        latest = self.save(edit, conclusion="New source reviewed")
        self.login("editor")
        stale = self.client.post(
            edit, self.payload | {"state": state, "conclusion": "Keep my edit"}
        )
        self.assertContains(stale, "Keep my edit", status_code=409)
        self.assertContains(stale, latest, status_code=409)
        self.assertEqual(BriefRevision.objects.count(), 2)
        self.assertContains(self.client.get(latest), "New source reviewed")

    def test_changed_or_archived_sources_block_download_and_reopening_old_links(self):
        url = self.save()
        self.act(url, "issue")
        current = BriefRevision.objects.get()
        review = self.client.get(url).context["review"]
        self.client.post(self.url("archive", self.other), {"confirm": "on"})
        page = self.client.get(url)
        self.assertContains(page, str(self.other.pk))
        self.assertNotContains(page, "Disclosure preview")
        self.assertNotContains(page, "Download reviewed revision")
        self.assertEqual(
            self.client.post(url, {"review": review, "action": "download"}).status_code,
            409,
        )
        old = self.link("brief_original", current.pk, 2)
        self.assertRedirects(self.client.get(old), url)
        edit = self.link("brief_edit", current.pk)
        revised = self.save(edit, **{"exhibit-2-remove": "1"})
        self.assertEqual(len(BriefRevision.objects.get(number=2).exhibits), 1)
        TextEvidence.objects.filter(pk=self.first.pk).update(sha256="b" * 64)
        self.assertContains(
            self.client.get(revised), "Preview and download are blocked"
        )
        self.assertEqual(self.act(revised, "issue").status_code, 409)

    @override_settings(PANDECT_CLOUDFLARE_SEARCH=CONFIG)
    @patch("core.case_search.discovery.related_sources")
    def test_local_packet_search_survives_clear_and_paging(self, search):
        self.case.external_ai_enabled = True
        self.case.save(update_fields=["external_ai_enabled"])
        picker = self.url("packet") + "?important=1&local_only=1"
        page = self.client.post(
            picker, {"action": "clear", "local_only": "1"}, follow=True
        )
        self.assertTrue(page.context["search_permitted"])
        self.assertTrue(page.context["local_only"])
        self.assertFalse(page.context["important_only"])
        page = self.client.post(page.context["picker_url"], {"page": "2"}, follow=True)
        self.assertTrue(page.context["local_only"])
        response = self.client.post(
            page.context["picker_url"],
            {"action": "filter", "q": "notes", "local_only": "1"},
        )
        self.assertTrue(response.context["local_only"])
        search.assert_not_called()

    def test_attachment_citation_never_selects_the_parent_checksum(self):
        call_key = uuid4()
        url = call_attachment_url(self.case.pk, "phone-call", call_key, uuid4())
        parent = reverse(
            "core:evidence:detail", args=[self.case.pk, "phone-call", call_key]
        )
        self.assertIn(str(call_key), brief_source_url(self.case, {"url": parent}))
        derived = reverse("core:analysis:detail", args=[self.case.pk, uuid4()])
        for citation in (
            {"url": derived, "original_url": parent},
            {"url": url},
            {"original_url": url},
            {"url": self.url("detail", self.first), "attachment_label": "Transcript"},
        ):
            self.assertEqual(brief_source_url(self.case, citation), "")

    def test_case_boundaries_role_loss_and_citation_handoffs(self):
        url = self.save()
        revision = BriefRevision.objects.get()
        self.assertEqual(
            self.client.get(
                self.start.replace("selection=", "selection=X")
            ).status_code,
            404,
        )
        CaseMembership.objects.create(
            case=self.other_case, user=self.users["editor"], role="editor"
        )
        foreign = TextEvidence.objects.create(
            case=self.other_case,
            uploaded_by=self.users["editor"],
            title="Other",
            body="private",
        )
        self.assertEqual(
            self.client.get(
                self.index + f"?kind=text&original={foreign.pk}"
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(
                reverse("cases:brief_revision", args=[self.other_case.pk, revision.pk])
            ).status_code,
            404,
        )
        handoff = brief_source_url(
            self.case,
            {
                "original_url": self.url("detail", self.first),
                "quote": "Do not transfer wording",
            },
        )
        self.assertContains(self.client.get(handoff), "Start a new brief")
        self.assertNotIn("wording", handoff)
        for target in (
            "https://example.test/a",
            url,
            self.url("detail", foreign, case=self.other_case),
        ):
            self.assertEqual(brief_source_url(self.case, {"url": target}), "")
        self.login("viewer")
        self.assertContains(self.client.get(url), "Disclosure preview")
        self.assertEqual(self.act(url, "issue").status_code, 403)
        self.assertEqual(
            self.client.get(self.link("brief_edit", revision.pk)).status_code, 403
        )
        self.login("editor")
        review = self.client.get(url).context["review"]
        CaseMembership.objects.filter(
            case=self.case, user=self.users["editor"]
        ).delete()
        for path in (url, self.index, self.link("brief_original", revision.pk, 1)):
            self.assertEqual(self.client.get(path).status_code, 404)
        self.assertEqual(
            self.client.post(url, {"review": review, "action": "issue"}).status_code,
            404,
        )

    def test_transfer_and_deletion_inventory_keep_the_reviewed_reference(self):
        self.save()
        revision = BriefRevision.objects.get()
        self.assertEqual(case_deletion_review(self.case)[0]["brief_revision_count"], 1)
        graph, _ = capture(self.case)
        restored = validated_instances(graph)["cases.briefrevision"][revision.pk]
        self.assertEqual(restored.exhibits, revision.exhibits)
        record = graph["records"]["cases.briefrevision"][0]
        for key, invalid in (
            ("title", "  "),
            ("conclusion", ""),
            ("conclusion", "a" * 6001),
            ("questions", "a" * 3001),
        ):
            with self.subTest(key=key):
                original = record[key]
                record[key] = invalid
                with self.assertRaises(GraphError):
                    validated_instances(graph)
                record[key] = original
        record["exhibits"][0]["version"] = "invalid"
        with self.assertRaises(GraphError):
            validated_instances(graph)
        self.login("owner")
        self.users["owner"].is_superuser = True
        self.users["owner"].save(update_fields=["is_superuser"])
        delete = self.url("delete", self.first)
        review = self.client.get(delete)
        self.assertContains(review, "Case brief exhibit")
        response = self.client.post(
            delete, {"confirm": "on", "revision": review.context["deletion_revision"]}
        )
        self.assertEqual(response.status_code, 302)
        graph, _ = capture(self.case)
        self.assertIn(str(self.first.pk), {ref["id"] for ref in graph["unavailable"]})
        self.assertContains(
            self.client.get(self.link("brief_revision", revision.pk)),
            str(self.first.pk),
        )
