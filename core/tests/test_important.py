"""Case-scoped marks and attributed notes on retained evidence and findings."""

import re
from html import unescape
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from allauth.account.models import EmailAddress
from django.test import Client, TestCase
from django.urls import reverse

from cases.models import CaseMembership
from core.analysis.navigation import finding_url
from core.analysis.services import start_run
from core.analysis.worker import process_run
from core.models import AnalysisResult, ImportantItem, ImportantNote
from core.tests.testing import EvidenceViewTestMixin
from text.models import TextEvidence


class ImportantItemTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.source = self.text()
        self.login("owner")

    def important_url(self, name, **kwargs):
        return reverse(
            f"core:important:{name}", kwargs={"case_id": self.case.pk, **kwargs}
        )

    def mark_url(self, **kwargs):
        return self.important_url(
            "mark_evidence", **{"kind": "text", "evidence_id": self.source.pk, **kwargs}
        )

    def mark_evidence(self):
        self.assertEqual(
            self.client.post(self.mark_url(), {"action": "mark"}).status_code, 302
        )
        return ImportantItem.objects.get(case=self.case, evidence_id=self.source.pk)

    def add_note(self, saved, body):
        return self.client.post(
            self.important_url("notes", item_id=saved.pk), {"body": body}
        )

    def run_entities(self, source, *, previous_run=None):
        run, _ = start_run(
            self.users["owner"],
            self.case.pk,
            "entities",
            [{"kind": "text", "id": source.pk}],
            previous_run=previous_run,
        )
        process_run(run.pk)
        return run, AnalysisResult.objects.get(run=run)

    def test_shared_notes_stay_attributed_and_readable_after_unmarking(self):
        original = self.url("detail", self.source)
        index = self.important_url("list")
        self.assertNotContains(self.client.get(index), self.source.title)
        self.assertContains(self.client.get(original), "Mark important")
        self.login("editor")
        saved = self.mark_evidence()
        marked_at = saved.marked_at
        self.assertEqual(saved.marked_by, self.users["editor"])
        self.assertEqual(self.mark_evidence().marked_at, marked_at)
        self.assertContains(self.client.get(index), self.source.title)

        editor_body = "Compare with the retained source. <b>Quoted label</b>"
        self.assertEqual(self.add_note(saved, editor_body).status_code, 302)
        self.login("owner")
        owner_body = "Review the sequence next."
        self.assertEqual(self.add_note(saved, owner_body).status_code, 302)
        self.assertCountEqual(
            ImportantNote.objects.filter(item=saved).values_list("author_id", "body"),
            [
                (self.users["editor"].pk, editor_body),
                (self.users["owner"].pk, owner_body),
            ],
        )

        self.assertEqual(
            self.client.post(self.mark_url(), {"action": "unmark"}).status_code, 302
        )
        self.assertNotContains(self.client.get(index), self.source.title)
        notes = self.important_url("notes", item_id=saved.pk)
        self.assertContains(self.client.get(original), notes)
        self.assertEqual(
            self.add_note(saved, "Cannot append while unmarked").status_code, 403
        )
        self.login("viewer")
        response = self.client.get(notes)
        self.assertContains(response, "&lt;b&gt;Quoted label&lt;/b&gt;")
        self.assertContains(response, owner_body)
        self.assertNotContains(response, 'name="body"')

        self.login("owner")
        self.assertEqual(self.mark_evidence().pk, saved.pk)
        self.assertContains(self.client.get(index), self.source.title)
        self.assertEqual(ImportantNote.objects.filter(item=saved).count(), 2)

    def test_current_case_permissions_and_post_only_marks(self):
        saved = self.mark_evidence()
        index = self.important_url("list")
        notes = self.important_url("notes", item_id=saved.pk)
        self.assertEqual(self.client.get(self.mark_url()).status_code, 405)
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.users["owner"])
        self.assertEqual(
            client.post(self.mark_url(), {"action": "unmark"}).status_code, 403
        )
        self.assertEqual(
            client.post(notes, {"body": "Unverified submission"}).status_code, 403
        )

        self.login("viewer")
        self.assertContains(self.client.get(index), self.source.title)
        self.assertEqual(self.client.get(notes).status_code, 200)
        self.assertEqual(self.add_note(saved, "Viewer submission").status_code, 403)
        self.assertEqual(
            self.client.post(self.mark_url(), {"action": "unmark"}).status_code, 403
        )
        CaseMembership.objects.filter(
            case=self.case, user=self.users["editor"]
        ).delete()
        for role in ("editor", "outsider"):
            with self.subTest(role=role):
                self.login(role)
                self.assertEqual(self.client.get(index).status_code, 404)
                self.assertEqual(self.client.get(notes).status_code, 404)
                self.assertEqual(
                    self.add_note(saved, "Cross-case submission").status_code, 404
                )
                self.assertEqual(
                    self.client.post(self.mark_url(), {"action": "unmark"}).status_code,
                    404,
                )

        foreign_source = TextEvidence.objects.create(
            case=self.other_case,
            uploaded_by=self.users["outsider"],
            title="Foreign source",
            body="Synthetic foreign content",
        )
        self.assertEqual(
            self.client.post(
                self.mark_url(case_id=self.other_case.pk), {"action": "mark"}
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.get(
                self.important_url(
                    "notes", case_id=self.other_case.pk, item_id=saved.pk
                )
            ).status_code,
            404,
        )
        self.login("owner")
        self.assertEqual(
            self.client.post(
                self.mark_url(evidence_id=foreign_source.pk), {"action": "mark"}
            ).status_code,
            404,
        )
        self.assertEqual(ImportantItem.objects.count(), 1)
        self.assertFalse(ImportantNote.objects.exists())

    def test_unverified_account_cannot_read_or_change_shared_items(self):
        saved = self.mark_evidence()
        EmailAddress.objects.filter(user=self.users["owner"]).update(verified=False)
        index = self.important_url("list")
        notes = self.important_url("notes", item_id=saved.pk)
        verify = reverse("account_email")
        self.assertRedirects(
            self.client.get(index), verify, fetch_redirect_response=False
        )
        self.assertRedirects(
            self.client.get(notes), verify, fetch_redirect_response=False
        )
        self.assertRedirects(
            self.add_note(saved, "Blocked until verification."),
            verify,
            fetch_redirect_response=False,
        )
        self.assertRedirects(
            self.client.post(self.mark_url(), {"action": "unmark"}),
            verify,
            fetch_redirect_response=False,
        )
        self.assertFalse(ImportantNote.objects.filter(item=saved).exists())
        saved.refresh_from_db()
        self.assertIsNotNone(saved.marked_at)

    def test_home_links_recent_marks_and_omits_archived_sources(self):
        saved = self.mark_evidence()
        self.add_note(saved, "Unpublished note body")
        home = reverse("core:analysis:index", args=[self.case.pk])
        notes = self.important_url("notes", item_id=saved.pk)
        response = self.client.get(home)
        self.assertContains(response, notes)
        self.assertContains(response, "Notes (1)")
        self.assertNotContains(response, "Unpublished note body")
        self.client.post(self.url("archive", self.source), {"confirm": "on"})
        self.assertNotContains(self.client.get(home), notes)
        self.assertNotContains(
            self.client.get(home, headers={"X-Pandect-Live": "collection"}), notes
        )

    def test_archive_hides_mark_and_notes_until_restored(self):
        saved = self.mark_evidence()
        self.assertEqual(self.add_note(saved, "Retained annotation.").status_code, 302)
        response = self.client.post(self.url("archive", self.source), {"confirm": "on"})
        self.assertEqual(response.status_code, 302)
        self.source.refresh_from_db()
        self.assertTrue(self.source.is_archived)
        response = self.client.get(self.important_url("list"))
        self.assertNotContains(response, self.source.title)
        self.assertEqual(self.add_note(saved, "Archive edit denied.").status_code, 404)
        self.assertEqual(
            self.client.post(self.url("restore", self.source)).status_code, 302
        )
        self.assertContains(
            self.client.get(self.important_url("list")), self.source.title
        )
        for body in ("\n \t", "Evidence " * 501):
            with self.subTest(length=len(body)):
                response = self.add_note(saved, body)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.context["form"]["body"].errors)
        self.assertEqual(
            list(saved.notes.values_list("body", flat=True)), ["Retained annotation."]
        )

    def test_short_finding_value_retains_its_candidate_label(self):
        source = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Invoice correspondence",
            body="The invoice says 04/03/26.",
        )
        run, result = self.run_entities(source)
        item_index = next(
            index
            for index, item in enumerate(result.data["items"])
            if item["label"] == "Date candidate"
        )
        mark_url = self.important_url(
            "mark_finding", run_id=run.pk, item_index=item_index
        )
        self.assertEqual(
            self.client.post(mark_url, {"action": "mark"}).status_code, 302
        )
        saved = ImportantItem.objects.get(finding_result=result, item_index=item_index)
        for url in (
            self.important_url("list"),
            self.important_url("notes", item_id=saved.pk),
        ):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertContains(response, "04/03/26")
                self.assertContains(response, "Date candidate")
                self.assertContains(response, "From Invoice correspondence")

    def test_equal_finding_titles_have_distinct_locators_and_exact_marks(self):
        sources = [
            TextEvidence.objects.create(
                case=self.case,
                uploaded_by=self.users["owner"],
                title="Dispatch",
                body=f"Version {n} for dispatch@example.test.",
            )
            for n in range(3)
        ]
        results = []
        for source in sources:
            run, result = self.run_entities(source)
            results.append(result)
            if source != sources[-1]:
                self.client.post(
                    self.important_url("mark_finding", run_id=run.pk, item_index=0),
                    {"action": "mark"},
                )
        self.login("viewer")
        links = []
        for url in [
            self.important_url("list"),
            reverse("core:analysis:index", args=[self.case.pk]),
        ]:
            response = self.client.get(url)
            for source, result in zip(sources[:2], results[:2], strict=True):
                label = (
                    f"dispatch@example.test · From Dispatch · Text {str(source.pk)[:8]}"
                    f" · Result {str(result.pk)[:8]}, item 1"
                )
                self.assertContains(response, f'aria-label="Notes for {label} (0)"')
            self.assertNotContains(response, "Add note for")
        for row in self.client.get(self.important_url("list")).context["rows"]:
            target = row["target"]
            links.append(target["link_label"])
            self.assertContains(
                self.client.get(row["notes_url"]), target["source_label"]
            )
            self.assertContains(
                self.client.get(target["original_url"]), "Back to Important items"
            )
        self.assertEqual(len(set(links)), 2)
        findings = self.client.get(reverse("core:analysis:browse", args=[self.case.pk]))
        self.assertEqual(
            {row["result_id"] for row in findings.context["rows"] if row["important"]},
            {result.pk for result in results[:2]},
        )
        self.assertContains(findings, '<span class="badge">Important</span>', count=2)
        for source in sources:
            reader = self.client.get(self.url("detail", source))
            (finding,) = reader.context["findings_page"]
            self.assertEqual(finding["important"], source != sources[-1])

    def test_same_value_in_one_original_distinguishes_each_item_and_rerun(self):
        source = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Dispatch",
            body="dispatch@example.test and again dispatch@example.test",
        )
        first, saved = self.run_entities(source)
        second, repeated = self.run_entities(source, previous_run=first)
        marks = [(first, saved, 0), (first, saved, 1), (second, repeated, 0)]
        for run, _, index in marks:
            self.client.post(
                self.important_url("mark_finding", run_id=run.pk, item_index=index),
                {"action": "mark"},
            )
        response = self.client.get(self.important_url("list"))
        for _, result, index in marks:
            label = (
                f"dispatch@example.test · From Dispatch · Text {str(source.pk)[:8]}"
                f" · Result {str(result.pk)[:8]}, item {index + 1}"
            )
            self.assertContains(
                response, f'aria-label="Notes for {label} (0)"', count=1
            )
            self.assertContains(response, f'aria-label="Add note for {label}"', count=1)

    def test_finding_citation_returns_through_mark_and_preserves_catalogue_filters(
        self,
    ):
        source = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Invoice correspondence",
            body="The invoice says 04/03/26.",
        )
        run, result = self.run_entities(source)
        item_index = next(
            index
            for index, item in enumerate(result.data["items"])
            if item["label"] == "Date candidate"
        )
        finding = finding_url(
            self.case.pk,
            run.pk,
            item_index,
            history={"return_findings": "method=entities&page=2"},
        )
        response = self.client.get(finding)
        match = re.search(
            r'href="([^"]+source_return=[^"]+)">Invoice correspondence', response.text
        )
        self.assertIsNotNone(match)
        original_url = unescape(match[1])
        original = self.client.get(original_url)
        self.assertContains(
            original,
            '<mark id="cited-passage" tabindex="-1">04/03/26</mark>',
            html=True,
        )
        self.assertContains(original, "Back to finding")
        finding_back = original.context["citation_back_url"]
        self.assertEqual(
            parse_qs(urlsplit(finding_back).query)["return_findings"],
            ["method=entities&page=2"],
        )
        marked = self.client.post(
            original.context["important_action_url"],
            {
                "action": "mark",
                "reader_return": original.context["important_reader_return"],
            },
        )
        self.assertEqual(marked["Location"], original_url)
        self.assertContains(self.client.get(marked["Location"]), "Back to finding")

    def test_exact_finding_survives_rerun_and_withholds_unavailable_content(self):
        source = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Archived correspondence",
            body="Send to first@example.test or second@example.test.",
        )
        run, result = self.run_entities(source)
        mark_url = self.important_url("mark_finding", run_id=run.pk, item_index=1)
        self.assertEqual(
            self.client.post(mark_url, {"action": "mark"}).status_code, 302
        )
        saved = ImportantItem.objects.get(finding_result=result, item_index=1)
        self.assertEqual(
            self.add_note(saved, "Check the second address.").status_code, 302
        )
        self.assertEqual(
            self.client.post(
                self.important_url("mark_finding", run_id=run.pk, item_index=999),
                {"action": "mark"},
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                self.important_url("mark_finding", run_id=uuid4(), item_index=1),
                {"action": "mark"},
            ).status_code,
            404,
        )
        rerun, rerun_result = self.run_entities(source, previous_run=run)
        self.assertNotEqual(result.pk, rerun_result.pk)
        index = self.important_url("list")
        response = self.client.get(index)
        self.assertContains(response, f"/{run.pk}/?", count=1)
        self.assertContains(response, "#finding-2")
        self.assertNotContains(response, f"/{rerun.pk}/?")
        catalogue = reverse("core:analysis:browse", args=[self.case.pk])
        rows = self.client.get(catalogue, {"history": "all"}).context["rows"]
        self.assertEqual(
            [(row["result_id"], row["item_index"]) for row in rows if row["important"]],
            [(result.pk, 1)],
        )
        self.assertFalse(
            any(row["important"] for row in self.client.get(catalogue).context["rows"])
        )

        # Simulate a retained snapshot that no longer matches its source.
        TextEvidence.objects.filter(pk=source.pk).update(sha256="a" * 64)
        response = self.client.get(index)
        self.assertNotContains(response, "second@example.test")
        self.assertNotContains(response, f"/{run.pk}/?")
        self.assertEqual(
            self.client.get(self.important_url("notes", item_id=saved.pk)).status_code,
            404,
        )
        self.assertEqual(self.add_note(saved, "No longer available.").status_code, 404)
        self.assertTrue(ImportantNote.objects.filter(item=saved).exists())
