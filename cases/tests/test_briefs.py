"""Synthetic case disclosures, concurrency and retained references."""

import csv
import json
from io import StringIO
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from allauth.account.models import EmailAddress
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.template.defaultfilters import filesizeformat
from django.test import TestCase, override_settings
from django.urls import reverse

from cases.deletion import case_deletion_review
from cases.models import BriefRevision, CaseMembership
from cases.transfer_graph import capture
from cases.transfer_records import GraphError
from cases.transfer_validation import validated_instances
from core.analysis.errors import AnalysisError
from core.case_search.tests.fixtures import CONFIG
from core.evidence.retention import set_evidence_archive
from core.parsers import PREVIEW_BUSY_MESSAGE
from core.templatetags.evidence_links import brief_source_url
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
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

    def test_exhibit_schedule_matches_the_issued_copy(self):
        url = self.save(
            **{
                "title": "Gate, south",
                "exhibit-1-include_checksum": "on",
                "exhibit-2-date": "",
                "exhibit-2-excerpt": '=1+1, "quoted"\n[withheld]',
            }
        )
        for action in ("csv", "json"):
            self.assertEqual(self.act(url, action).status_code, 409)
        self.assertEqual(self.act(url, "issue").status_code, 302)
        revision = BriefRevision.objects.get()
        self.save(self.link("brief_edit", revision.pk), title="Private new draft")
        page = self.client.get(url)
        for action in ("csv", "json"):
            response = self.act(
                url, action, title="Forged", **{"exhibit-2-excerpt": "Replaced"}
            )
            self.assertEqual(
                response["Content-Disposition"],
                f'attachment; filename="exhibit-schedule-1.{action}"',
            )
            self.assertIn("no-store", response["Cache-Control"])
            self.assertEqual(
                response.content.decode(), page.context["schedule"][action]
            )
            for private in (
                "Forged",
                "Replaced",
                "Private new draft",
                "Who opened the gate?",
                "The accounts conflict.",
                str(revision.pk),
                str(self.first.pk),
                "Original café",
                "editor@example.test",
            ):
                self.assertNotContains(response, private)
        rows = json.loads(page.context["schedule"]["json"])
        self.assertEqual([row["number"] for row in rows], [1, 2])
        self.assertEqual(
            rows[0],
            {
                "schema": "pandect.exhibits.v1",
                "brief_title": "Gate, south",
                "revision": 1,
                "cutoff": "2026-10-07",
                "number": 1,
                "title": "Exhibit 1",
                "role": "Supporting material",
                "date": "2026-10-06",
                "wording": "Investigator paraphrase",
                "excerpt": "Entry [name withheld] <gate>",
                "citation": "Line 1",
                "source_sha256": self.first.sha256,
            },
        )
        self.assertEqual(rows[1]["date"], "")
        self.assertEqual(rows[1]["role"], "Contrary material")
        self.assertEqual(rows[1]["source_sha256"], "")
        self.assertEqual(rows[1]["excerpt"], '=1+1, "quoted"\n[withheld]')
        table = list(
            csv.DictReader(StringIO(page.context["schedule"]["csv"], newline=""))
        )
        self.assertEqual(len(table), 2)
        for source, row in zip(rows, table, strict=True):
            for key, value in source.items():
                expected = str(value)
                if expected.startswith("="):
                    expected = "Text · " + expected
                self.assertEqual(row[key], expected)

    def test_schedule_download_requires_current_review_and_access(self):
        url = self.save()
        draft = self.client.get(url).context["review"]
        self.act(url, "issue")
        ticket = self.client.get(url).context["review"]
        for action in ("csv", "json"):
            self.assertEqual(self.act(url, action, review=draft).status_code, 409)
        self.login("viewer")
        for action in ("csv", "json"):
            self.assertEqual(self.act(url, action).status_code, 403)
        self.login("editor")
        CaseMembership.objects.filter(
            case=self.case, user=self.users["editor"]
        ).delete()
        for action in ("csv", "json"):
            self.assertEqual(
                self.client.post(url, {"action": action, "review": ticket}).status_code,
                404,
            )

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

    def test_unavailable_exhibit_keeps_submitted_fields_but_blocks_saving(self):
        self.save()
        revision = BriefRevision.objects.get()
        edit = self.link("brief_edit", revision.pk)
        state = self.client.get(edit).context["state"]
        self.client.post(self.url("archive", self.other), {"confirm": "on"})
        data = self.payload | {
            "state": state,
            "exhibit-2-title": "Submitted title",
            "exhibit-2-citation": "Page 17, line 5",
            "exhibit-2-excerpt": "Unsaved <wording>",
            "exhibit-2-kind": "unresolved",
            "exhibit-2-date": "2026-10-02",
            "exhibit-2-include_checksum": "on",
        }
        page = self.client.post(edit, data)
        self.assertContains(page, "Unavailable version")
        self.assertContains(page, "Submitted title")
        self.assertContains(page, "Page 17, line 5")
        self.assertContains(page, "Unsaved &lt;wording&gt;")
        self.assertNotContains(page, "Unsaved <wording>")
        self.assertContains(page, 'value="unresolved" selected')
        self.assertContains(page, 'value="2026-10-02"')
        self.assertTrue(page.context["rows"][1]["form"]["include_checksum"].value())
        self.assertEqual(BriefRevision.objects.count(), 1)
        self.assertNotContains(self.client.get(edit), "Unsaved")
        self.assertEqual(
            self.client.post(edit, data | {"exhibit-2-remove": "1"}).status_code, 302
        )
        self.assertEqual(len(BriefRevision.objects.get(number=2).exhibits), 1)

    def test_busy_verification_preserves_work_and_can_be_retried(self):
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["editor"],
            title="Receipt",
            file=ContentFile(b"Paper receipt", name="receipt.txt"),
        )
        with patch("cases.briefs.verify_file_contents") as verify:
            picked = self.client.get(
                self.index + f"?kind=document&original={document.pk}"
            )
            start = self.link("brief_new") + "?selection=" + picked.context["selection"]
            state = self.client.get(start).context["state"]
            verify.assert_not_called()
        data = self.payload | {"state": state, "exhibit-1-excerpt": "Keep this wording"}
        with patch("core.parsers.PREVIEW_WAITERS.acquire", return_value=False):
            busy = self.client.post(start, data)
            self.assertContains(busy, PREVIEW_BUSY_MESSAGE, status_code=503)
            self.assertContains(busy, "Keep this wording", status_code=503)
            self.assertNotContains(busy, "Unavailable version", status_code=503)
            self.assertFalse(BriefRevision.objects.exists())
        saved = self.client.post(start, data)
        self.assertEqual(saved.status_code, 302)
        url = saved.url
        ticket = self.client.get(url).context["review"]
        with patch("core.parsers.PREVIEW_WAITERS.acquire", return_value=False):
            for response in [
                self.client.get(url),
                self.client.post(url, {"action": "issue", "review": ticket}),
            ]:
                self.assertContains(response, PREVIEW_BUSY_MESSAGE, status_code=503)
                self.assertNotContains(response, "Disclosure preview", status_code=503)
                self.assertNotContains(
                    response, "Restore the original", status_code=503
                )
        self.assertIsNone(BriefRevision.objects.get().reviewed_at)
        self.assertEqual(self.act(url, "issue").status_code, 302)

    def test_file_limit_is_cumulative_and_removed_exhibits_cost_no_reads(self):
        files = [
            DocumentEvidence.objects.create(
                case=self.case,
                uploaded_by=self.users["editor"],
                title=name,
                file=ContentFile(b"12345", name=f"{name}.txt"),
            )
            for name in ("One", "Two")
        ]
        picked = self.client.post(
            self.url("packet"), {"source": [f"document:{f.pk}" for f in files]}
        )
        token = parse_qs(urlsplit(picked.url).query)["selection"][0]
        start = self.link("brief_new") + "?selection=" + token
        state = self.client.get(start).context["state"]
        data = self.payload | {"state": state, "exhibit-1-excerpt": "Keep this text"}
        with (
            patch("cases.briefs.MAX_BYTES", 9),
            patch("core.storage.open_private_file") as opened,
        ):
            blocked = self.client.post(start, data)
            self.assertContains(blocked, "Remove a file", status_code=422)
            self.assertContains(blocked, "Keep this text", status_code=422)
            self.assertFalse(BriefRevision.objects.exists())
            opened.assert_not_called()
        with patch("cases.briefs.MAX_BYTES", 10):
            url = self.client.post(start, data).url
            self.assertEqual(self.act(url, "issue").status_code, 302)
        saved = BriefRevision.objects.get()
        edit = self.link("brief_edit", saved.pk)
        ticket = self.client.get(url).context["review"]
        tour = self.link("brief_walkthrough", saved.pk) + "?show=1"
        with patch("cases.briefs.MAX_BYTES", 5):
            with patch("core.storage.open_private_file") as opened:
                page = self.client.get(url)
                self.assertContains(page, "Remove a file", status_code=422)
                self.assertNotContains(page, "Disclosure preview", status_code=422)
                denied = self.client.post(url, {"review": ticket, "action": "download"})
                self.assertEqual(denied.status_code, 422)
                self.assertNotIn("Content-Disposition", denied)
                self.assertEqual(self.client.get(tour).status_code, 422)
                opened.assert_not_called()
            revised = self.save(edit, **{"exhibit-2-remove": "1"})
            self.assertContains(self.client.get(revised), "Disclosure preview")

    def test_removing_the_only_file_needs_no_preview_slot(self):
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["editor"],
            title="Receipt",
            file=ContentFile(b"Receipt", name="receipt.txt"),
        )
        picked = self.client.post(
            self.url("packet"),
            {"source": [f"text:{self.first.pk}", f"document:{document.pk}"]},
        )
        token = parse_qs(urlsplit(picked.url).query)["selection"][0]
        start = self.link("brief_new") + "?selection=" + token
        editor = self.client.get(start)
        self.assertContains(editor, filesizeformat(document.byte_size))
        self.assertContains(editor, "Files can total up to")
        with patch("core.parsers.PREVIEW_WAITERS.acquire", return_value=False) as slot:
            url = self.save(start, **{"exhibit-2-remove": "1"})
            self.assertContains(self.client.get(url), "Disclosure preview")
            slot.assert_not_called()

    def test_verification_deadline_blocks_an_incomplete_read_and_allows_retry(self):
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["editor"],
            title="Receipt",
            file=ContentFile(b"a" * 65537, name="receipt.txt"),
        )
        selected = self.client.get(
            self.index + f"?kind=document&original={document.pk}"
        )
        url = self.save(
            self.link("brief_new") + "?selection=" + selected.context["selection"]
        )
        ticket = self.client.get(url).context["review"]
        with (
            patch("cases.briefs.monotonic", return_value=0),
            patch("core.storage.monotonic", side_effect=[0, 100]),
        ):
            timed_out = self.client.post(url, {"review": ticket, "action": "issue"})
            self.assertContains(timed_out, PREVIEW_BUSY_MESSAGE, status_code=503)
            self.assertNotContains(timed_out, "Disclosure preview", status_code=503)
            self.assertIsNone(BriefRevision.objects.get().reviewed_at)
        self.assertEqual(self.act(url, "issue").status_code, 302)

    def file_brief(self, original=b"Recorded statement"):
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["editor"],
            title="Gate record",
            file=ContentFile(original, name="gate.txt"),
        )
        selected = self.client.get(
            self.index + f"?kind=document&original={document.pk}"
        )
        start = self.link("brief_new") + "?selection=" + selected.context["selection"]
        return self.save(start), document

    def test_preview_rechecks_membership_even_when_storage_times_out(self):
        url, _ = self.file_brief()

        def revoke(*args, **kwargs):
            CaseMembership.objects.filter(
                case=self.case, user=self.users["editor"]
            ).delete()
            raise AnalysisError("preview_busy")

        with patch("cases.briefs.verify_file_contents", side_effect=revoke):
            self.assertEqual(self.client.get(url).status_code, 404)

    def test_preview_rechecks_active_sources_after_verifying_storage(self):
        url, document = self.file_brief()

        def archive(*args, **kwargs):
            set_evidence_archive(
                self.users["editor"],
                self.case.pk,
                "document",
                document.pk,
                archived=True,
            )

        with patch("cases.briefs.verify_file_contents", side_effect=archive) as verify:
            page = self.client.get(url)
        verify.assert_called_once()
        self.assertNotContains(page, "Disclosure preview")
        self.assertNotContains(page, "Preview CSV schedule")
        self.assertContains(page, "Preview and download are blocked")

    def test_issue_and_download_recheck_the_actor_after_file_verification(self):
        url, _ = self.file_brief()
        editor = self.users["editor"]

        def deactivate(*args, **kwargs):
            type(editor).objects.filter(pk=editor.pk).update(is_active=False)

        def unverify(*args, **kwargs):
            EmailAddress.objects.filter(user=editor).update(verified=False)

        ticket = self.client.get(url).context["review"]
        with patch("cases.briefs.verify_file_contents", side_effect=deactivate):
            blocked = self.client.post(url, {"action": "issue", "review": ticket})
        self.assertEqual(blocked.status_code, 403)
        self.assertIsNone(BriefRevision.objects.get().reviewed_at)
        type(editor).objects.filter(pk=editor.pk).update(is_active=True)
        self.assertEqual(self.act(url, "issue").status_code, 302)
        ticket = self.client.get(url).context["review"]
        for action in ("csv", "json", "download"):
            with (
                self.subTest(action=action),
                patch(
                    "cases.briefs.verify_file_contents", side_effect=unverify
                ) as verify,
            ):
                blocked = self.client.post(url, {"action": action, "review": ticket})
                verify.assert_called_once()
                self.assertEqual(blocked.status_code, 403)
                self.assertNotIn("Content-Disposition", blocked)
            EmailAddress.objects.filter(user=editor).update(verified=True)

    def test_file_integrity_is_checked_at_preview_issue_and_download(self):
        original = b"Recorded statement"
        url, document = self.file_brief(original)
        path = self.media_root / document.file.name
        draft = self.client.get(url)
        self.assertContains(draft, "Disclosure preview")
        path.write_bytes(b"X" * len(original))
        self.assertContains(self.client.get(url), "Preview and download are blocked")
        self.assertEqual(
            self.client.post(
                url, {"action": "issue", "review": draft.context["review"]}
            ).status_code,
            409,
        )
        self.assertIsNone(BriefRevision.objects.get().reviewed_at)
        path.write_bytes(original)
        self.assertEqual(self.act(url, "issue").status_code, 302)
        ticket = self.client.get(url).context["review"]
        for content in (original[:-1], original + b"!", b"Y" * len(original), None):
            with self.subTest(content=content):
                if content is None:
                    path.unlink()
                else:
                    path.write_bytes(content)
                for action in ("download", "csv", "json"):
                    blocked = self.client.post(
                        url, {"action": action, "review": ticket}
                    )
                    self.assertContains(blocked, str(document.pk), status_code=409)
                    self.assertNotIn("Content-Disposition", blocked)
        path.write_bytes(original)
        self.assertIn("Content-Disposition", self.act(url, "download"))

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
        for action in ("download", "csv", "json"):
            blocked = self.client.post(url, {"review": review, "action": action})
            self.assertEqual(blocked.status_code, 409)
            self.assertNotIn("Content-Disposition", blocked)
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
