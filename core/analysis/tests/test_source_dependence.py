"""Contrary source reviews stay with one exact, authorized pair."""

from unittest.mock import patch
from urllib.parse import urlencode

from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.http import Http404
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils.html import escape

from cases.models import CaseMembership
from core.analysis.navigation import finding_url, run_url
from core.analysis.projection import equivalence_key
from core.analysis.retries import retry_analysis
from core.analysis.services import start_run
from core.analysis.source_dependence import compare_sources
from core.analysis.source_picker import source_choices
from core.analysis.source_resolution import resolve_active_inputs
from core.analysis.sources import selection, source_id
from core.analysis.tests.report_fixtures import ReportTestMixin
from core.analysis.tests.test_gateway import CONFIG
from core.analysis.tests.test_long_wording import numbered_pair
from core.analysis.tests.testing import external_grant_kwargs, mock_worker_operation
from core.analysis.worker import process_run
from core.case_search.material import rows
from core.evidence.citation_navigation import citation_link
from core.models import AnalysisResult, AnalysisReview, AnalysisRun
from document.models import DocumentEvidence
from document.tests.test_comparison import extract
from phone.models import (
    CallEvidenceAttachment,
    CommunicationContext,
    TextMessageEvidence,
)
from text.models import TextEvidence

PASSAGE = "The night ferry was diverted to the west dock"


class SourceDependenceTests(ReportTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.login("editor")

    def note(self, title, body=PASSAGE):
        return self._record(TextEvidence, {}, {"title": title, "body": body})

    def document(self, name):
        return self._record(
            DocumentEvidence,
            {},
            {
                "title": f"Publication {name}",
                "source": f"Press desk {name}",
                "file": ContentFile(f"Notice. {PASSAGE}.".encode(), name=name),
            },
        )

    def start(self, *tokens, operation="source_dependence", **kwargs):
        return start_run(
            self.users["editor"],
            self.case.pk,
            operation,
            [selection(token) for token in tokens],
            **kwargs,
        )[0]

    def complete(self, *tokens, **kwargs):
        run = self.start(*tokens, **kwargs)
        with patch("core.analysis.gateway.GatewayClient.infer") as infer:
            process_run(run.pk)
        infer.assert_not_called()
        run.refresh_from_db()
        self.assertEqual(run.status, "complete", run.error_code)
        return run

    def review(
        self, run, index=0, decision="accepted", revision="", comment="Same release"
    ):
        return self.client.post(
            reverse(
                "core:analysis:source_review",
                args=[self.case.pk, run.pk],
                query={"finding": index + 1},
            ),
            {"decision": decision, "comment": comment, "revision": revision},
        )

    def test_files_partial_quotation_and_independently_similar_account(self):
        original, copy = self.document("wire.txt"), self.document("edition.txt")
        cited = self.note(
            "Local report", f"On Wednesday: {PASSAGE.lower()}! Check returns."
        )
        similar = self.note(
            "Later account", "Another late boat arrived at the west dock on Tuesday."
        )
        extracted = self.complete(f"document:{original.pk}", operation="native_text")
        AnalysisRun.objects.filter(pk=extracted.pk).update(status="partial")
        version = f"document:{original.pk}:-:{extracted.result.pk}"
        with self.assertRaisesMessage(ValidationError, "one version"):
            self.start(version, f"document:{original.pk}")
        run = self.complete(
            version, f"document:{copy.pk}", f"text:{cited.pk}", f"text:{similar.pk}"
        )
        result = run.result
        self.assertFalse(result.provenance["external_processing"])
        self.assertEqual(result.provenance["source_inputs"], run.inputs)
        self.assertEqual(result.findings.count(), 0)
        self.assertEqual(result.data["metrics"]["Wording pairs compared"], 3)
        byte_pair, quote, *others = result.data["items"]
        self.assertEqual(byte_pair["values"]["File SHA-256"], original.sha256)
        self.assertEqual(quote["label"], "Shared wording")
        first, second = quote["anchors"]
        self.assertEqual(first["derived_result_id"], str(extracted.result.pk))
        self.assertTrue(first["extraction_ranges"])
        self.assertEqual(cited.body[second["start"] : second["end"]], PASSAGE.lower())
        self.assertEqual([item["label"] for item in others], ["Origin unresolved"] * 4)
        DocumentEvidence.objects.filter(pk=original.pk).update(source="Later label")
        page = self.client.get(finding_url(self.case.pk, run.pk, 0))
        self.assertContains(page, "Partial extraction")
        for item in (original, copy):
            self.assertContains(page, item.source)
            self.assertContains(page, self.url("detail", item, "document"))
        self.assertContains(page, original.sha256)
        page = self.client.get(finding_url(self.case.pk, run.pk, 1))
        self.assertContains(page, PASSAGE)
        self.assertContains(page, PASSAGE.lower())
        self.assertContains(page, "Open original")
        self.assertEqual(DocumentEvidence.objects.count(), 2)

    def test_audio_byte_domain_and_off_page_additions(self):
        document, call = self.document("audio.bin"), self.call()
        audio = self._record(
            CallEvidenceAttachment,
            {},
            {
                "phone_call": call,
                "file": ContentFile(document.file.read(), name="call.wav"),
            },
        )
        transcript = self._record(
            CallEvidenceAttachment,
            {},
            {
                "phone_call": call,
                "transcript": PASSAGE,
            },
        )
        tokens = [f"phone-call:{call.pk}:{item.pk}" for item in (audio, transcript)]
        choices = source_choices(self.case, "source_dependence", selected=tokens)
        self.assertEqual([key for key, _ in choices.retained], tokens)
        self.assertIn("call.wav", dict(choices)[tokens[0]])
        with patch("core.analysis.source_picker.SOURCE_PAGE_SIZE", 1):
            page = source_choices(self.case, "source_dependence", selected=tokens)
        self.assertEqual(page.retained, choices.retained)
        with self.assertRaisesMessage(ValidationError, "call recording"):
            self.start(f"document:{document.pk}", f"phone-call:{call.pk}")
        run = self.complete(f"document:{document.pk}", *tokens)
        self.assertEqual(run.result.data["metrics"]["File pairs compared"], 1)
        self.assertEqual(
            run.result.data["items"][0]["values"]["File SHA-256"], audio.audio_sha256
        )
        self.assertNotEqual(audio.audio_sha256, audio.sha256)
        self.assertContains(
            self.client.get(run_url(self.case.pk, run.pk)), f"#attachment-{audio.pk}"
        )

    def test_imported_template_and_competing_decisions_preserve_both_reasons(self):
        template = "Please include the reference number on all further correspondence"
        export = self.document("export.txt")
        message = self._record(
            TextMessageEvidence,
            {},
            {
                "title": "Request",
                "sender": self.person,
                "recipient": self.person,
                "body": f"Refund request. {template}.",
            },
        )
        CommunicationContext.objects.create(
            case=self.case,
            message=message,
            source_document=export,
            source_sha256=export.sha256,
            source_row=42,
            source_start=5,
            source_end=15,
            parser_version="synthetic.v1",
            timezone="UTC",
            raw_sender="Synthetic",
        )
        other = self.note("Repair", f"Inspection report. {template}.")
        run = self.complete(f"text-message:{message.pk}", f"text:{other.pk}")
        url = run_url(self.case.pk, run.pk)
        self.assertContains(
            self.client.get(url), "Imported from Publication export.txt · Export row 42"
        )
        self.assertEqual(self.review(run, comment="  ").status_code, 400)
        self.assertEqual(self.review(run, index=222).status_code, 404)
        self.assertFalse(AnalysisReview.objects.exists())
        self.assertEqual(self.review(run).status_code, 302)
        first = run.result.reviews.get()
        self.login("owner")
        rejected = {
            "decision": "rejected",
            "comment": "Only a common template <script>",
        }
        conflict = self.review(run, **rejected)
        self.assertContains(conflict, "Another review was saved", status_code=409)
        self.assertContains(
            conflict, "Only a common template &lt;script&gt;", status_code=409
        )
        self.assertEqual(run.result.reviews.count(), 1)
        self.assertEqual(
            self.review(run, revision=first.pk, **rejected).status_code, 302
        )
        self.login("viewer")
        reviewed = self.client.get(url)
        for text in (
            "Rejected",
            "Only a common template &lt;script&gt;",
            "Accepted",
            "Same release",
            "owner",
            "editor",
        ):
            self.assertContains(reviewed, text)
        self.assertNotContains(reviewed, "Save decision")
        self.assertEqual(self.review(run).status_code, 403)
        self.assertEqual(run.result.reviews.count(), 2)

    def test_pair_review_keeps_its_cited_origin_on_save_and_conflict(self):
        run = self.complete(
            f"text:{self.note('Notice').pk}", f"text:{self.note('Copy').pk}"
        )
        origin = reverse(
            "core:search:results",
            args=[self.case.pk],
            query={"q": "ferry", "local_only": "1"},
        )
        reader = finding_url(self.case.pk, run.pk, 0)
        link = citation_link(reader, origin, self.case.pk, "Back to case search")
        page = self.client.get(link)
        action = reverse(
            "core:analysis:source_review",
            args=[self.case.pk, run.pk],
            query=page.context["review_query"] | {"finding": 1},
        )
        self.assertContains(page, f'action="{escape(action)}"')
        self.assertContains(page, f'href="{escape(link)}">Cancel</a>')
        decision = {"decision": "accepted", "comment": "Same notice"}
        self.assertRedirects(self.client.post(action, decision), link)
        conflict = self.client.post(action, decision)
        self.assertContains(conflict, f'href="{escape(origin)}"', status_code=409)
        self.assertContains(conflict, f'action="{escape(action)}"', status_code=409)
        self.assertContains(
            conflict, f'href="{escape(link)}">Cancel</a>', status_code=409
        )

    def test_review_keeps_url_text_in_filters_and_ignores_unsigned_returns(self):
        run = self.complete(
            f"text:{self.note('Notice').pk}", f"text:{self.note('Copy').pk}"
        )
        outside = "https://example.test/report?version=2#details"
        filters = urlencode({"q": outside})
        action = reverse(
            "core:analysis:source_review",
            args=[self.case.pk, run.pk],
            query={"finding": 1, "source_return": outside, "return_findings": filters},
        )
        response = self.client.post(action, {"decision": "accepted", "comment": "Copy"})
        self.assertRedirects(
            response,
            reverse(
                "core:analysis:detail",
                args=[self.case.pk, run.pk],
                query={"page": 1, "finding": 1, "return_findings": filters},
                fragment="finding-1",
            ),
        )

    def test_chains_and_cycles_never_propagate_review_or_imply_independence(self):
        tokens = [f"text:{self.note(str(i), f'Account {i}').pk}" for i in range(3)]
        run = self.complete(*tokens)
        for index in (0, 1):
            self.assertEqual(
                self.review(run, index, comment="Reported common bulletin").status_code,
                302,
            )
        overview = self.client.get(run_url(self.case.pk, run.pk))
        self.assertContains(overview, "Unreviewed", count=1)
        self.assertEqual(self.review(run, 2).status_code, 302)
        cycle = self.client.get(run_url(self.case.pk, run.pk))
        self.assertContains(cycle, "Shared source · Accepted", count=3)
        self.assertContains(cycle, "never establishes independent support")
        latest = run.result.reviews.get(item_index=2)
        self.assertEqual(
            self.review(run, 2, "unresolved", latest.pk, "Unverified").status_code, 302
        )
        self.assertContains(
            self.client.get(run_url(self.case.pk, run.pk)), "Shared source · Unresolved"
        )
        successor = self.complete(*tokens, previous_run=run)
        self.assertFalse(successor.result.reviews.exists())
        self.assertContains(self.review(run), "Review closed", status_code=409)
        self.assertEqual(run.result.reviews.count(), 4)

    @override_settings(PANDECT_AI_GATEWAY=CONFIG)
    def test_claim_warning_requires_current_acceptance_and_relevant_quotations(self):
        for claim_text, support_text, relevant in (
            (PASSAGE, PASSAGE, True),
            ("The harbour closed.", "The harbour is shut.", False),
        ):
            footer = "Please do not reply to this automated response"
            message = self._record(
                TextMessageEvidence,
                {},
                {
                    "title": "Claim",
                    "sender": self.person,
                    "recipient": self.person,
                    "body": f"{claim_text} Update. {footer}",
                },
            )
            report = self.note("Notice", f"{support_text} Notice. {footer}")
            second = self.note("Dispatch", f"{support_text} Dispatch. {footer}")
            context = self.note("Other comparison input", "Unrelated background.")
            # An earlier common passage is longer than the footer in the first pair.
            tokens = (
                f"text-message:{message.pk}",
                f"text:{report.pk}",
                f"text:{second.pk}",
            )
            comparison = self.complete(*tokens, f"text:{context.pk}")
            claim = self.start(
                *tokens,
                operation="claim_comparison",
                parameters={
                    "claim": {
                        "source_id": source_id(selection(tokens[0])),
                        "start": 0,
                        "end": len(claim_text),
                    },
                },
                **external_grant_kwargs(self.case, "claim_comparison"),
            )
            reply = {
                "items": [
                    {
                        "source_id": source_id(selection(token)),
                        "status": "supporting",
                        "quote": support_text,
                        "reason": "Also reports the event.",
                    }
                    for token in tokens[1:]
                ]
            }
            with patch("core.analysis.gateway.GatewayClient.infer", return_value=reply):
                process_run(claim.pk)
            url = run_url(self.case.pk, claim.pk)
            initial = self.client.get(url)
            self.assertContains(initial, "Potentially supporting")
            self.assertNotContains(initial, "View source review")
            self.assertEqual(self.review(comparison).status_code, 302)
            self.assertEqual(self.review(comparison, 1).status_code, 302)
            if relevant:
                with patch(
                    "core.analysis.source_reviews.resolve_active_inputs",
                    wraps=resolve_active_inputs,
                ) as resolve:
                    self.assertContains(
                        self.client.get(url), "View source review", count=2
                    )
                    resolve.assert_called_once_with(comparison, self.case)
                    self.client.post(self.url("archive", context))
                    self.assertNotContains(self.client.get(url), "View source review")
                    self.assertEqual(resolve.call_count, 2)
                self.client.post(self.url("restore", context))
                self.assertEqual(
                    self.review(
                        comparison,
                        decision="rejected",
                        revision=comparison.result.reviews.get(item_index=0).pk,
                    ).status_code,
                    302,
                )
                self.assertContains(self.client.get(url), "View source review", count=1)
            else:
                self.assertNotContains(self.client.get(url), "View source review")

    def test_paged_literal_changes_keep_both_acquisitions_and_current_review(self):
        original, edit = numbered_pair(1400)
        left, right = self.note("First", original), self.note("Second", edit)
        copy = self.note("Another acquisition", original)
        tokens = [f"text:{item.pk}" for item in (left, right, copy)]
        run = self.complete(*tokens)
        self.assertEqual(run.method_version, "2")
        result = run.result
        self.assertEqual(len(result.data["items"]), 3)
        self.assertEqual(
            [len(i["differences"]) for i in result.data["items"]], [200, 0, 200]
        )
        self.assertEqual(len(result.data["acquisitions"]), 3)
        link = finding_url(self.case.pk, run.pk, 0, history={"difference_page": 20})
        action = reverse(
            "core:analysis:source_review",
            args=[self.case.pk, run.pk],
            query={"finding": 1, "difference_page": 20},
        )
        self.assertContains(self.client.get(link), f'action="{escape(action)}"')
        invalid = self.client.post(action, {"decision": "unresolved"})
        self.assertContains(invalid, "Difference 200", status_code=400)
        self.assertEqual(
            invalid.context["differences"][-1]["origin"],
            link.replace("#finding-1", "#difference-200"),
        )
        response = self.client.post(
            action, {"decision": "unresolved", "comment": "Check the amended totals"}
        )
        self.assertRedirects(response, link)
        self.login("viewer")
        page = self.client.get(link)
        self.assertContains(page, "Difference 200")
        self.assertContains(page, "<mark>2399</mark>")
        self.assertContains(page, "<mark>8399</mark>")
        self.assertContains(page, "Check the amended totals")
        self.assertNotContains(page, "Save decision")
        self.assertEqual(len(page.context["differences"]), 10)
        row = page.context["differences"][-1]
        for side, expected in zip(row["sides"], ("2399", "8399"), strict=True):
            url = side["links"][0][1]
            self.assertIn("?passage=", url)
            self.assertContains(
                self.client.get(url),
                f'id="cited-passage" tabindex="-1">{expected}</mark>',
            )
        self.login("editor")
        next_run = self.complete(*tokens, previous_run=run)
        self.assertEqual(next_run.result.data, result.data)
        self.assertEqual(result.reviews.get().comment, "Check the amended totals")
        self.assertFalse(next_run.result.reviews.exists())

    def test_differences_open_the_selected_pdf_page_and_withhold_stale_offsets(self):
        first, second = [
            extract(
                self.case, name, PASSAGE, f"The initial estimate was {value} dollars."
            )
            for name, value in (("Notice", 600), ("Amendment", 900))
        ]
        tokens = [
            f"document:{record.pk}:-:{choice['result_id']}"
            for record, choice in (first, second)
        ]
        run = self.complete(*tokens)
        detail = finding_url(self.case.pk, run.pk, 0)
        page = self.client.get(detail)
        self.assertContains(page, "<mark>600</mark>")
        self.assertContains(page, "<mark>900</mark>")
        pending = self.start(*tokens)
        (row,) = page.context["differences"]
        for side, entry, number in zip(
            row["sides"], run.inputs, ("600", "900"), strict=True
        ):
            self.assertEqual(len(entry["extraction_sha256"]), 64)
            extraction = AnalysisResult.objects.get(pk=entry["result_id"])
            self.assertEqual(
                side["links"],
                [("Page 2", finding_url(self.case.pk, extraction.run_id, 1))],
            )
            self.assertContains(
                self.client.get(side["links"][0][1]), f"{number} dollars"
            )
        data = extraction.data
        data["items"][1]["anchors"][0]["page"] = 1
        AnalysisResult.objects.filter(pk=extraction.pk).update(data=data)
        self.assertEqual(process_run(pending.pk), "source_changed")
        self.assertContains(self.client.get(detail), "Result withheld")
        self.assertEqual(self.review(run).status_code, 409)
        download = reverse("core:analysis:download", args=[self.case.pk, run.pk])
        self.assertEqual(self.client.get(download).status_code, 404)
        _, created, issue = retry_analysis(
            self.users["editor"], self.case.pk, pending.pk
        )
        self.assertFalse(created)
        self.assertEqual(issue, "source_changed")

    @override_settings(PANDECT_AIRGAP=False)
    def test_new_comparisons_keep_the_query_and_result_out_of_hosted_search(self):
        tokens = [f"text:{self.note(title).pk}" for title in ("Notice", "Wire")]
        chooser = reverse("core:analysis:create", args=[self.case.pk])
        with patch("core.analysis.submission_views.related_sources") as related:
            response = self.client.post(
                chooser,
                {
                    "browse_sources": "search",
                    "q": "Notice",
                    "operation": "source_dependence",
                },
            )
        related.assert_not_called()
        self.assertContains(response, "Notice")
        with patch("core.case_search.indexing.changed") as index:
            run = self.complete(*tokens)
        index.assert_not_called()
        self.assertFalse(
            rows(self.case, "report", "").filter(pk=run.result.pk).exists()
        )

    def test_version_one_keeps_its_decision_and_rerun_pins_the_same_extraction(self):
        original = self.document("report.txt")
        extraction = self.complete(f"document:{original.pk}", operation="native_text")
        note = self.note("Handwritten copy")
        tokens = (f"document:{original.pk}:-:{extraction.result.pk}", f"text:{note.pk}")
        run = self.complete(*tokens)
        self.assertEqual(
            self.review(run, comment="Both reproduce the original.").status_code, 302
        )
        run.method_version = "1"
        run.inputs[0].pop("extraction_sha256")
        AnalysisRun.objects.filter(pk=run.pk).update(
            inputs=run.inputs, method_version="1", equivalence_key=equivalence_key(run)
        )
        run.refresh_from_db()
        detail = self.client.get(finding_url(self.case.pk, run.pk, 0))
        self.assertContains(detail, "Both reproduce the original.")
        self.assertContains(detail, "Review closed")
        self.assertEqual(self.review(run).status_code, 409)
        successor = self.complete(*tokens, previous_run=run)
        self.assertEqual(successor.inputs[0]["result_id"], run.inputs[0]["result_id"])
        self.assertIn("extraction_sha256", successor.inputs[0])
        self.assertFalse(successor.result.reviews.exists())

    def test_interruption_retains_no_partial_pairs_and_retry_is_idempotent(self):
        sources = [
            self.note(str(n), text)
            for n, text in enumerate((*numbered_pair(1400), PASSAGE))
        ]
        run = self.start(*(f"text:{item.pk}" for item in sources))
        with patch("text.analysis.deterministic.monotonic", side_effect=[0, 1, 10]):
            self.assertEqual(process_run(run.pk), "wording_time_limit")
        self.assertFalse(AnalysisResult.objects.filter(run=run).exists())
        retry, created, issue = retry_analysis(
            self.users["editor"], self.case.pk, run.pk
        )
        self.assertTrue(created, issue)
        self.assertEqual(retry.inputs, run.inputs)
        self.assertEqual(process_run(retry.pk), str(retry.result.pk))
        self.assertEqual(process_run(retry.pk), "complete")
        self.assertEqual(len(retry.result.data["items"]), 3)
        self.assertEqual(AnalysisResult.objects.count(), 1)

    def test_bounds_and_cross_case_inputs(self):
        tokens = [f"text:{self.note(str(i), 'one ' * 1250).pk}" for i in range(9)]
        for selection_tokens in (tokens[:1], tokens):
            with self.assertRaisesMessage(ValidationError, "2–8"):
                self.start(*selection_tokens)
        with self.assertRaisesMessage(ValidationError, "5,000"):
            self.start(tokens[0], f"text:{self.note('Oversized', 'word ' * 5001).pk}")
        foreign = self._record(
            TextEvidence,
            {"title": "Foreign", "body": PASSAGE},
            {
                "case": self.other_case,
                "uploaded_by": self.users["outsider"],
            },
        )
        with self.assertRaises(Http404):
            self.start(tokens[0], f"text:{foreign.pk}")
        run = self.complete(*tokens[:8])
        self.assertEqual(len(run.result.data["items"]), 28)
        self.assertEqual(run.result.data["metrics"]["Wording pairs compared"], 28)

    def test_archive_tamper_and_revocation_block_review_download_and_publication(self):
        first, second = self.note("First"), self.note("Second")
        tokens = (f"text:{first.pk}", f"text:{second.pk}")
        run = self.complete(*tokens)
        queued = self.start(*tokens)
        detail = run_url(self.case.pk, run.pk)
        download = reverse("core:analysis:download", args=[self.case.pk, run.pk])
        self.assertEqual(self.client.get(download).status_code, 200)
        self.client.post(self.url("archive", second))
        self.assertEqual(process_run(queued.pk), "source_archived")
        self.assertNotContains(self.client.get(detail), PASSAGE)
        self.assertEqual(self.client.get(download).status_code, 404)
        self.assertEqual(self.review(run).status_code, 409)
        self.client.post(self.url("restore", second))
        TextEvidence.objects.filter(pk=second.pk).update(body="Tampered")
        self.assertContains(self.client.get(detail), "Result withheld")
        self.assertEqual(self.review(run).status_code, 409)
        TextEvidence.objects.filter(pk=second.pk).update(body=second.body)
        self.assertContains(self.client.get(detail), PASSAGE)
        pending = self.start(*tokens)

        def revoke(sources, parameters):
            CaseMembership.objects.filter(
                case=self.case, user=self.users["editor"]
            ).delete()
            return compare_sources(sources, parameters)

        with mock_worker_operation(pending, revoke):
            self.assertEqual(process_run(pending.pk), "access_removed")
        self.assertFalse(AnalysisResult.objects.filter(run=pending).exists())
        self.assertEqual(self.review(run).status_code, 404)
        self.assertEqual(self.client.get(detail).status_code, 404)
        self.assertEqual(self.client.get(download).status_code, 404)
        self.assertFalse(AnalysisReview.objects.exists())
