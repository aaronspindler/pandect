"""Local reference review using retained synthetic originals only."""

import hashlib
from io import BytesIO
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.http import Http404
from django.test import TestCase, override_settings
from django.urls import reverse

from cases.models import CaseMembership
from cases.transfer_archive import TransferError
from cases.transfer_graph import capture
from cases.transfer_large_records import DiskRecords
from cases.transfer_publication import insert
from cases.transfer_records import GraphError, graph_file_id
from cases.transfer_validation import validate_files
from core.analysis.errors import AnalysisError
from core.analysis.navigation import finding_url
from core.analysis.retries import retry_analysis, retry_run
from core.analysis.services import start_run
from core.analysis.sources import source_id
from core.analysis.worker import process_run
from core.case_search.material import rows
from core.evidence.retention import set_evidence_archive
from core.models import (
    AnalysisReportIndex,
    AnalysisResult,
    AnalysisRun,
    ImportantItem,
    ImportantNote,
)
from core.parsers import run_parser
from core.storage import open_private_file, verify_file_contents
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from document.tests.test_analysis import pdf_bytes
from document.tests.test_references import iped_csv, iped_row, message


def selection(document):
    return {"kind": "document", "id": str(document.pk)}


def reply(identifier, parent):
    return message(identifier, f"In-Reply-To: <{parent}@test>\r\n")


@override_settings(PANDECT_AIRGAP=True)
class ReferenceCheckTests(EvidenceViewTestMixin, TestCase):
    def document(self, name, data, *, case=None):
        case = case or self.case
        return DocumentEvidence.objects.create(
            case=case,
            uploaded_by=case.owner,
            title=name,
            file=ContentFile(data, name=name),
        )

    def email(self, identifier, content):
        return self.document(f"{identifier}.eml", content)

    def start(self, *originals, role="editor", token=None, parameters=None):
        return start_run(
            self.users[role],
            self.case.pk,
            "exhibit_inventory" if parameters is not None else "email_references",
            [selection(item) for item in originals],
            parameters=parameters,
            submission_id=token,
        )[0]

    def check_run(self, run, expected="complete"):
        with (
            patch("core.analysis.gateway.GatewayClient.request") as provider,
            patch("core.case_search.indexing.changed") as index,
        ):
            result = process_run(run.pk)
        run.refresh_from_db()
        self.assertEqual(run.status, expected, run.error_code)
        provider.assert_not_called()
        index.assert_not_called()
        self.assertEqual(result, str(run.result.pk))
        self.assertEqual(process_run(run.pk), expected)
        self.assertFalse(run.external_processing)
        self.assertEqual(run.result.provenance["source_inputs"], run.inputs)
        self.assertFalse(AnalysisReportIndex.objects.filter(result=run.result).exists())
        self.assertFalse(run.result.passages.exists())
        self.assertFalse(run.result.findings.exists())
        self.assertFalse(
            rows(self.case, "report", "").filter(pk=run.result.pk).exists()
        )
        return run.result.data["items"]

    def urls(self, run):
        return [
            reverse(f"core:analysis:{name}", args=[self.case.pk, run.pk])
            for name in ("detail", "download")
        ]

    def seven(self):
        return [
            self.email("start", message("start")),
            self.email("reply", reply("reply", "start")),
            self.email("second", reply("second", "absent")),
            self.email("third", reply("third", "absent")),
            self.email("copy-1", message("same", body="First")),
            self.email("copy-2", message("same", body="Second")),
            self.email("last", reply("last", "same")),
        ]

    def test_seven_messages_one_gap_both_conflicts_and_separate_copies(self):
        original = self.seven()
        token = uuid4()
        run = self.start(*original, token=token)
        self.assertEqual(run, self.start(*original, token=token))
        gap, conflict, unique = self.check_run(run)
        self.assertEqual(len(run.result.data["email_headers"]), 7)
        self.assertEqual(gap["label"], "No match in selection")
        self.assertEqual(gap["values"]["Referenced ID"], "<absent@test>")
        self.assertEqual(gap["source_ids"], [s["id"] for s in run.inputs[2:4]])
        for anchor, source in zip(gap["anchors"], original[2:4], strict=True):
            self.assertEqual(anchor["raw_header"], "In-Reply-To: <absent@test>")
            self.assertEqual((anchor["line_start"], anchor["line_end"]), (3, 3))
            self.assertEqual(anchor["sha256"], source.sha256)
        self.assertEqual(conflict["label"], "Conflicting Message-ID claims")
        self.assertEqual(
            conflict["source_ids"], [run.inputs[n]["id"] for n in (6, 4, 5)]
        )
        self.assertEqual(unique["label"], "One candidate")
        self.assertEqual(unique["values"]["Referenced ID"], "<start@test>")
        added = self.email("renamed", message("start"))
        rerun = self.start(*original, added)
        copies = self.check_run(rerun)[-1]
        self.assertEqual(copies["label"], "Identical candidate copies")
        self.assertEqual(copies["values"]["Claiming acquisitions"], 2)
        self.assertEqual(len(set(copies["source_ids"])), 3)
        self.assertEqual(AnalysisRun.objects.count(), 2)

    def test_multiple_parents_cycles_context_and_partial_selection(self):
        a = self.email("a", message("a", "In-Reply-To: <b@test> <other@test>\r\n"))
        b = self.email("b", reply("b", "a"))
        thread = self.email("c", message("c", "References: <other@Test>\r\n"))
        self_ref = self.email("d", reply("d", "d"))
        noise = self.email("e", message("e", body="In-Reply-To: <body@test>"))
        items = self.check_run(self.start(a, b, thread, self_ref, noise))
        self.assertEqual(len(items), 5)
        self.assertEqual(sum(i["label"] == "Circular parent claim" for i in items), 3)
        self.assertIn("Multiple parents", items[0]["values"])
        self.assertEqual(items[-2]["values"]["Role"], "Thread context only")
        unclear = self.email("bad", b"Subject: no id\r\n\r\nQuoted text")
        gap, issue = self.check_run(self.start(thread, unclear), "partial")
        self.assertEqual(gap["label"], "No match · incomplete coverage")
        self.assertIn("Missing Message-ID", issue["values"]["Reason"])

    def parameters(self, report, inventory, **extra):
        return {
            "report": source_id(selection(report)),
            "inventory": source_id(selection(inventory)),
            "confirmed": True,
            **extra,
        }

    def test_report_cites_missing_b_duplicate_label_other_inventory_is_irrelevant(self):
        report = self.document(
            "report.pdf", pdf_bytes("Exhibit A", "Exhibit B", "Exhibit C")
        )
        export = self.document(
            "list.csv",
            iped_csv(
                iped_row("A"),
                iped_row("Exhibit C"),
                iped_row("C"),
                iped_row("B"),
                portuguese=True,
            ),
        )
        self.document("other.pdf", pdf_bytes("Exhibit B"))
        self.document("outside.csv", iped_csv(iped_row("Exhibit B", "secret")))
        params = self.parameters(report, export, rows=[2, 3, 4])
        run = self.start(report, export, parameters=params)
        items = self.check_run(run, "partial")
        self.assertEqual(
            [i["label"] for i in items[:3]],
            [
                "One inventory entry",
                "Missing from selected inventory",
                "Duplicate inventory label",
            ],
        )
        self.assertEqual(items[1]["anchors"][0]["page"], 2)
        self.assertEqual(items[1]["anchors"][1]["field"], "Marcador")
        self.assertEqual([a["source_row"] for a in items[2]["anchors"][1:]], [3, 4])
        self.assertEqual(run.result.data["metrics"]["Inventory SHA-256"], export.sha256)
        self.assertEqual(len(run.result.data["inventory"]["rows"]), 3)
        self.assertNotIn("secret", str(run.result.data))

    def test_renamed_verified_repeated_missing_conflicting_and_unchecked(self):
        data = b"synthetic original"
        md5 = hashlib.md5(data, usedforsecurity=False).hexdigest()
        sha1 = hashlib.sha1(data, usedforsecurity=False).hexdigest().upper()
        report = self.document(
            "report.pdf", pdf_bytes("Exhibit A, Exhibit B, Exhibit C.")
        )
        export = self.document(
            "list.csv",
            iped_csv(
                iped_row("A", "scan", md5=md5, sha1=sha1, track="T1"),
                iped_row("A", "scan", md5=md5, track="T1"),
                iped_row("B", "same.txt", sha1=sha1),
                iped_row("C", "missing", sha1="1" * 40),
                iped_row("D", "no hash"),
                iped_row("E", "renamed.txt", path="=<script>"),
                iped_row("F", "reported", md5=md5, sha1="b" * 40),
                iped_row("G", "same.txt"),
            ),
        )
        ref = self.document("supplied.txt", data)
        files = [
            ref,
            self.document("renamed.txt", data),
            self.document("same.txt", data),
            self.document("same.txt", b"different"),
        ]
        params = self.parameters(
            report, export, reference=source_id(selection(ref)), reference_row=2
        )
        run = self.start(report, export, *files, parameters=params)
        items = self.check_run(run, "partial")[3:]
        self.assertEqual(
            [i["label"] for i in items],
            [
                "Verified identical bytes",
                "Possible match",
                "File conflict",
                "No file match in selection",
                "Unchecked row",
                "Possible match",
                "File conflict",
                "File conflict",
            ],
        )
        self.assertEqual(items[0]["values"]["TrackId"], "T1")
        self.assertEqual(items[1]["values"]["Repeated TrackId"], "2 selected entries")
        self.assertIn("Different bytes", items[-1]["values"]["Reason"])
        self.assertEqual(items[0]["values"]["Candidate acquisitions"], 3)
        self.assertEqual(
            items[0]["anchors"][2]["comparison"], "Verified identical bytes"
        )
        self.assertEqual(
            items[0]["anchors"][2]["sha256"], hashlib.sha256(data).hexdigest()
        )
        self.assertEqual(items[0]["anchors"][2]["matching_digests"], ["MD5", "SHA1"])
        self.assertEqual(
            items[2]["anchors"][-1]["comparison"],
            "Conflict with reported size or digest",
        )
        self.assertEqual(len(run.result.data["files"]), 4)
        self.assertNotIn("HYPERLINK", str(run.result.data))

    def test_unreadable_or_ambiguous_material_never_resolves_a_label(self):
        report = self.document("scan.pdf", pdf_bytes(None, "Exhibit A-1", "Exhibit B"))
        export = self.document("labels.csv", iped_csv(iped_row("A | B")))
        run = self.start(report, export, parameters=self.parameters(report, export))
        ambiguous, gap, row = self.check_run(run, "partial")
        self.assertEqual(ambiguous["label"], "Unclear report reference")
        self.assertEqual(gap["label"], "No exact label · incomplete coverage")
        self.assertIn("Unclear exhibit label", row["values"]["Reason"])
        unsupported = self.document("other.csv", b"Name,Size,Label\nx,0,B")
        run = self.start(
            report, unsupported, parameters=self.parameters(report, unsupported)
        )
        items = self.check_run(run, "partial")
        self.assertFalse(any(i["label"] == "One inventory entry" for i in items))
        self.assertIn("15 IPED columns", str(run.result.data["warnings"]))

    def test_new_selection_rechecks_the_gap_and_retains_the_previous_review(self):
        replies = self.seven()[2:4]
        first = self.start(*replies)
        (gap,) = self.check_run(first)
        self.login("editor")
        detail, _ = self.urls(first)
        original = self.client.get(detail)
        self.assertContains(original, "Add emails and recheck")
        self.assertContains(original, "In-Reply-To: &lt;absent@test&gt;")
        self.assertContains(original, "?reference_line=3")
        mark = reverse("core:important:mark_finding", args=[self.case.pk, first.pk, 0])
        self.assertEqual(self.client.post(mark, {"action": "mark"}).status_code, 302)
        saved = ImportantItem.objects.get(finding_result=first.result, item_index=0)
        notes = reverse("core:important:notes", args=[self.case.pk, saved.pk])
        self.assertEqual(
            self.client.post(notes, {"body": "Check the next export."}).status_code, 302
        )
        self.assertTrue(
            ImportantNote.objects.filter(body="Check the next export.").exists()
        )
        supplied = self.email("new", message("absent"))
        chooser = reverse("core:analysis:create", args=[self.case.pk])
        choices = [f"document:{d.pk}" for d in replies]
        submission = {
            "operation": "email_references",
            "submission_id": original.context["recheck_submission_id"],
            "sources": choices,
        }
        draft = self.client.post(chooser, submission | {"browse_sources": "add"})
        self.assertEqual(draft.context["form"]["sources"].value(), choices)
        self.assertEqual(AnalysisRun.objects.count(), 1)
        choices.append(f"document:{supplied.pk}")
        queued = self.client.post(chooser, submission)
        self.assertEqual(queued.status_code, 302)
        later = AnalysisRun.objects.exclude(pk=first.pk).get()
        (found,) = self.check_run(later)
        self.assertEqual(found["label"], "One candidate")
        focused = self.client.get(finding_url(self.case.pk, later.pk, 0))
        url = self.url("detail", supplied, "document") + "?reference_line=2"
        self.assertContains(focused, url)
        reader = self.client.get(url)
        self.assertContains(reader, "Header at line 2")
        self.assertContains(reader, "<mark>Message-ID: &lt;absent@test&gt;</mark>")
        self.assertContains(self.client.get(notes), "Check the next export.")
        first.refresh_from_db()
        self.assertEqual(first.method_version, "1")
        self.assertEqual(len(first.inputs), 2)
        self.assertEqual(first.result.data["items"], [gap])
        self.assertEqual(gap["label"], "No match in selection")

    def test_inventory_requires_confirmation_assignments_and_exact_row_scope(self):
        report = self.document("one.pdf", pdf_bytes("Exhibit B", "Exhibit A"))
        export = self.document(
            "list.csv",
            iped_csv(iped_row("A", "file.txt", path="=<script>"), iped_row("C")),
        )
        file = self.document("file.txt", b"sample")
        params = self.parameters(report, export)
        invalid = (
            {"confirmed": False},
            {"report": params["inventory"]},
            {"rows": [1, 2]},
            {"rows": [2, 2]},
            {"rows": [130]},
            {"rows": ["2"]},
            {"reference_row": 2},
            {"reference": params["report"], "reference_row": 2},
            {"reference": source_id(selection(file)), "reference_row": 3, "rows": [2]},
        )
        for extra in invalid:
            with self.subTest(extra=extra), self.assertRaises(ValidationError):
                self.start(report, export, file, parameters=params | extra)
        self.login("editor")
        chooser = reverse("core:analysis:create", args=[self.case.pk])
        form = {
            "operation": "exhibit_inventory",
            "submission_id": uuid4(),
            f"assign:document:{report.pk}": "report",
            f"assign:document:{export.pk}": "inventory",
            f"assign:document:{file.pk}": "auto",
            "rows": "2",
        }
        missing = self.client.post(chooser, form)
        self.assertIn("confirmed", missing.context["form"].errors)
        self.assertFalse(AnalysisRun.objects.exists())
        form["confirmed"] = "on"
        page = self.client.post(
            chooser, form | {"browse_sources": "search", "q": "one"}
        )
        self.assertContains(page, "IPED row for the reference file")
        self.assertEqual(page.context["form"]["rows"].value(), "2")
        self.assertEqual(self.client.post(chooser, form).status_code, 302)
        run = AnalysisRun.objects.get()
        items = self.check_run(run)
        self.assertEqual(items[0]["label"], "Missing from selected inventory")
        self.assertEqual(items[2]["label"], "Possible match")
        self.assertEqual(run.parameters, params | {"rows": [2], "reference_row": None})
        detail, download = self.urls(run)
        page = self.client.get(detail)
        self.assertContains(
            page, self.url("detail", report, "document") + "?document_page=2"
        )
        url = self.url("detail", export, "document") + "?reference_line=2"
        self.assertContains(page, url)
        self.assertNotContains(page, "<script>")
        reader = self.client.get(url)
        self.assertContains(reader, "Inventory row 2")
        self.assertContains(reader, "=&lt;script&gt;")
        self.assertNotContains(reader, 'href="https://example.test/')
        self.assertNotIn(b"HYPERLINK", self.client.get(download).content)

    def test_readiness_roles_cross_case_limits_and_local_search(self):
        first = self.email("one", reply("reply", "absent"))
        outsider = self.document("other.eml", message("absent"), case=self.other_case)
        CaseMembership.objects.create(
            case=self.other_case, user=self.users["editor"], role="editor"
        )
        for role in ("outsider", "viewer"):
            with self.assertRaises((PermissionDenied, Http404)):
                self.start(first, role=role)
        with self.assertRaises(Http404):
            self.start(first, outsider)
        wrong = self.document("wrong.txt", message("absent"))
        for selection in ([first] * 17, [first, first], [wrong]):
            with self.assertRaises(ValidationError):
                self.start(*selection)
        with (
            self.settings(PANDECT_ANALYSIS_MAX_BYTES=10),
            self.assertRaises(ValidationError),
        ):
            self.start(first)
        self.login("editor")
        chooser = reverse("core:analysis:create", args=[self.case.pk])
        with (
            self.settings(PANDECT_AIRGAP=False),
            patch("core.analysis.submission_views.related_sources") as hosted,
        ):
            for operation in ("exhibit_inventory", "email_references"):
                page = self.client.post(
                    chooser,
                    {
                        "operation": operation,
                        "browse_sources": "search",
                        "submission_id": uuid4(),
                        "q": "one",
                    },
                )
                self.assertEqual(page.status_code, 200)
                self.assertTrue(page.context["local_only"])
                self.assertFalse(page.context["search_permitted"])
                self.assertNotContains(page, "other.eml")
            hosted.assert_not_called()
        self.assertNotContains(
            self.client.get(chooser, {"operation": "email_references"}), "wrong.txt"
        )
        run = self.start(first)
        (gap,) = self.check_run(run)
        self.assertEqual(gap["label"], "No match in selection")
        self.assertNotIn("other.eml", str(run.result.data))
        self.assertEqual(gap["values"]["Claiming acquisitions"], 0)

    def test_retry_after_interruption_reuses_only_the_selected_files(self):
        run = self.start(*self.seven()[2:4])
        with patch(
            "document.analysis.references.run_parser",
            side_effect=[{"fields": [], "issues": []}, AnalysisError("parser_timeout")],
        ):
            self.assertEqual(process_run(run.pk), "parser_timeout")
        self.assertFalse(AnalysisResult.objects.exists())
        self.email("absent", message("absent"))
        retry, created, error = retry_analysis(
            self.users["editor"], self.case.pk, run.pk
        )
        self.assertTrue(created, error)
        self.assertEqual(retry.inputs, run.inputs)
        (gap,) = self.check_run(retry)
        self.assertEqual(gap["label"], "No match in selection")
        self.assertEqual(AnalysisResult.objects.count(), 1)

    def test_revocation_before_execution_and_publication_prevents_results(self):
        reply = self.email("thread", message("abc", "References: <hidden@test>\r\n"))
        pending = self.start(reply)
        report = self.document("report.pdf", pdf_bytes("Exhibit A"))
        export = self.document("inventory.csv", iped_csv(iped_row("A")))
        during = self.start(report, export, parameters=self.parameters(report, export))

        def revoke(*args):
            parsed = run_parser(*args)
            if args[0] == "exhibit_inventory":
                CaseMembership.objects.filter(
                    case=self.case, user=self.users["editor"]
                ).delete()
            return parsed

        with patch("document.analysis.exhibits.run_parser", side_effect=revoke):
            self.assertEqual(process_run(during.pk), "access_removed")
        self.assertEqual(process_run(pending.pk), "access_removed")
        self.assertFalse(AnalysisResult.objects.exists())

    def test_publication_after_checksum_requires_an_active_actor(self):
        run = self.start(*self.seven()[2:4])
        actor = self.users["editor"]
        deadlines = []

        def deactivate(*args, **kwargs):
            verify_file_contents(*args, **kwargs)
            deadlines.append(kwargs["deadline"])
            actor.is_active = False
            actor.save(update_fields=["is_active"])

        with patch(
            "document.analysis.references.verify_file_contents", side_effect=deactivate
        ):
            self.assertEqual(process_run(run.pk), "access_removed")
        self.assertFalse(AnalysisResult.objects.exists())
        self.assertIsNotNone(deadlines[0])
        self.assertEqual(deadlines[0], deadlines[1])

    def test_changed_original_blocks_publication_retry_review_and_export(self):
        file = self.email("reply", reply("reply", "absent"))
        saved = self.start(file)
        self.check_run(saved)
        pending = self.start(file)
        swapped = False

        def swap(*args):
            nonlocal swapped
            parsed = run_parser(*args)
            swapped = True
            return parsed

        def read(record, case_id, **kwargs):
            if swapped and record.pk == file.pk:
                return BytesIO(b"x" * file.byte_size)
            return open_private_file(record, case_id, **kwargs)

        self.login("editor")
        detail, download = self.urls(saved)
        with (
            patch("document.analysis.references.run_parser", side_effect=swap),
            patch("core.storage.open_private_file", side_effect=read),
        ):
            self.assertEqual(process_run(pending.pk), "source_changed")
            self.assertEqual(
                retry_analysis(self.users["editor"], self.case.pk, saved.pk)[2],
                "source_changed",
            )
            self.assertContains(self.client.get(detail), "Result withheld")
            self.assertEqual(self.client.get(download).status_code, 404)
        self.assertEqual(AnalysisResult.objects.count(), 1)

    def test_archived_inventory_and_loss_of_access_hide_all_rows(self):
        report = self.document("report.pdf", pdf_bytes("Exhibit A"))
        export = self.document(
            "items.csv", iped_csv(iped_row("A", path="private-marker"))
        )
        params = self.parameters(report, export)
        saved = self.start(report, export, parameters=params)
        self.check_run(saved, "partial")
        detail, download = self.urls(saved)
        self.login("viewer")
        self.assertContains(self.client.get(detail), "private-marker")
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        for url in [
            detail,
            download,
            self.url("detail", export, "document") + "?reference_line=2",
        ]:
            self.assertEqual(self.client.get(url).status_code, 404)
        pending = self.start(report, export, parameters=params)
        self.login("owner")
        actor = self.users["owner"]
        set_evidence_archive(actor, self.case.pk, "document", export.pk, archived=True)
        self.assertEqual(process_run(pending.pk), "source_archived")
        self.assertEqual(
            retry_analysis(actor, self.case.pk, saved.pk)[2], "source_archived"
        )
        page = self.client.get(detail)
        self.assertContains(page, "Result withheld")
        self.assertNotContains(page, "private-marker")
        self.assertEqual(self.client.get(download).status_code, 404)

    def test_case_transfer_keeps_private_review_out_of_search(self):
        run = self.start(self.email("reply", reply("reply", "absent")))
        self.check_run(run)
        result = run.result
        graph, files = capture(self.case)
        self.case.delete()
        restored = insert(
            graph,
            self.users["outsider"],
            "Imported selection",
            {row["id"]: row["key"] for row in files},
        )
        report = AnalysisResult.objects.get(case=restored, pk=result.pk)
        self.assertEqual(report.data, result.data)
        self.assertFalse(AnalysisReportIndex.objects.filter(result=report).exists())
        self.assertFalse(report.findings.exists())

    def test_folded_and_repeated_positions_open_each_exact_original(self):
        data = message(
            "reply",
            "In-Reply-To:\r\n <absent@test>\r\nReferences: <absent@test>\r\n",
            body="x" * (2 * 1024 * 1024 + 1),
        )
        source = self.email("oversized", data)
        run = self.start(source)
        (item,) = self.check_run(run)
        self.assertEqual(len(item["source_ids"]), 1)
        self.assertEqual(len(item["anchors"]), 2)
        self.login("viewer")
        detail, download = self.urls(run)
        page = self.client.get(detail)
        self.assertContains(page, "Lines 3–4")
        self.assertContains(page, "Line 5")
        self.assertNotContains(page, "Add emails and recheck")
        for line, header in ((3, "In-Reply-To"), (5, "References")):
            url = self.url("detail", source, "document") + f"?reference_line={line}"
            self.assertContains(page, url)
            reader = self.client.get(url)
            self.assertContains(reader, f"<mark>{header}:")
            self.assertContains(reader, "Only reference headers available")
        results = self.client.get(download)
        self.assertEqual(results.status_code, 200)
        self.assertIn("no-store", results["Cache-Control"])
        self.assertNotIn(b"x" * 500, results.content)

    def test_zero_references_and_bounded_report_with_missing_requested_row(self):
        email = self.email("orphan", message("alone"))
        self.assertEqual(self.check_run(self.start(email)), [])
        report = self.document("long.pdf", pdf_bytes("Exhibit A, " * 129))
        export = self.document("inventory.csv", iped_csv(iped_row("A")))
        params = self.parameters(report, export, rows=[2, 3])
        run = self.start(report, export, parameters=params)
        first, _ = self.check_run(run, "partial")
        self.assertEqual(first["values"]["Report mentions"], 128)
        warnings = " ".join(run.result.data["warnings"])
        self.assertIn("128 exhibit references", warnings)
        self.assertIn("absent from this export", warnings)

    def test_compound_labels_cannot_resolve_to_an_unrelated_prefix(self):
        report = self.document(
            "ambiguous.pdf",
            pdf_bytes(
                "Exhibit 1,000 and Exhibit A - 1",
                "Exhibit A, Exhibit B.",
                "Exhibit C / D",
                "Exhibit A & B",
                "Exhibit A / Exhibit B.",
            ),
        )
        inventory = self.document(
            "labels.csv",
            iped_csv(iped_row("1"), iped_row("A"), iped_row("B"), iped_row("C")),
        )
        run = self.start(
            report, inventory, parameters=self.parameters(report, inventory)
        )
        items = self.check_run(run, "partial")
        self.assertEqual(
            [
                item["values"]["Report text"]
                for item in items
                if item["label"] == "Unclear report reference"
            ],
            ["Exhibit 1,000", "Exhibit A - 1", "Exhibit C / D", "Exhibit A & B"],
        )
        matches = [
            item["values"] for item in items if item["label"] == "One inventory entry"
        ]
        self.assertEqual(
            [(m["Exhibit"], m["Report mentions"]) for m in matches],
            [("A", 2), ("B", 2)],
        )

    def test_current_access_after_checksum_and_preview_including_failure(self):
        mail = self.email("private", reply("reply", "hidden"))
        run = self.start(mail)
        self.check_run(run)
        self.login("viewer")
        viewer = self.users["viewer"]
        reader = self.url("detail", mail, "document") + "?reference_line=3"

        def revoke(*args, **kwargs):
            CaseMembership.objects.filter(case=self.case, user=viewer).delete()
            if fail:
                raise AnalysisError("source_changed")
            if url == reader:
                return run_parser(*args, **kwargs)

        for url in [*self.urls(run), reader]:
            target = (
                "document.previews.run_parser"
                if url == reader
                else "document.analysis.references.verify_file_contents"
            )
            for fail in (False, True):
                with (
                    self.subTest(url=url, fail=fail),
                    patch(target, side_effect=revoke),
                ):
                    page = self.client.get(url)
                    self.assertEqual(page.status_code, 404)
                    self.assertNotIn(b"hidden@test", page.content)
                CaseMembership.objects.create(
                    case=self.case, user=viewer, role="viewer"
                )

    def test_archive_during_verification_and_revocation_during_retry(self):
        mail = self.email("private", reply("reply", "hidden"))
        saved = self.start(mail)
        self.check_run(saved)
        self.login("viewer")

        def archive(*args, **kwargs):
            set_evidence_archive(
                self.case.owner, self.case.pk, "document", mail.pk, archived=True
            )

        def revoke(*args, **kwargs):
            CaseMembership.objects.filter(
                case=self.case, user=self.users["editor"]
            ).delete()

        for url in self.urls(saved):
            with (
                self.subTest(url=url),
                patch(
                    "document.analysis.references.verify_file_contents",
                    side_effect=archive,
                ),
            ):
                self.assertNotIn(b"hidden@test", self.client.get(url).content)
            set_evidence_archive(
                self.case.owner, self.case.pk, "document", mail.pk, archived=False
            )
        # An archive committed after the byte check still blocks the locked retry.
        with patch(
            "core.analysis.retries.verified_reference_sources", side_effect=archive
        ):
            self.assertEqual(
                retry_analysis(self.case.owner, self.case.pk, saved.pk)[2],
                "source_archived",
            )
        set_evidence_archive(
            self.case.owner, self.case.pk, "document", mail.pk, archived=False
        )
        with (
            patch(
                "document.analysis.references.verify_file_contents", side_effect=revoke
            ),
            self.assertRaises(Http404),
        ):
            retry_analysis(self.users["editor"], self.case.pk, saved.pk)
        self.assertFalse(AnalysisRun.objects.filter(previous_run=saved).exists())

    def open_file(self, key):
        for item in DocumentEvidence.objects.filter(case=self.case):
            if graph_file_id("document.documentevidence", item.pk) == key:
                return item.file.open("rb")
        self.fail("Unknown original")

    def test_import_rechecks_email_headers_and_inventory_decisions(self):
        mail = self.email("reply", reply("reply", "absent"))
        run = self.start(mail)
        self.check_run(run)
        report = self.document("one.pdf", pdf_bytes("Exhibit A"))
        export = self.document("list.csv", iped_csv(iped_row("A", "test.txt")))
        candidate = self.document("test.txt", b"file")
        inventory = self.start(
            report, export, candidate, parameters=self.parameters(report, export)
        )
        self.check_run(inventory)
        graph, _ = capture(self.case)
        validate_files(graph, self.open_file)
        results = {r["run_id"]: r for r in graph["records"]["core.analysisresult"]}
        email = results[str(run.pk)]
        exhibit = results[str(inventory.pk)]
        anchor = email["data"]["items"][0]["anchors"][0]
        label, row = exhibit["data"]["items"]
        for obj, key, bad in (
            (anchor, "raw_header", "In-Reply-To: <different@test>"),
            (anchor, "line_start", 33),
            (label["anchors"][0], "page", 3),
            (label["anchors"][1], "source_row", 5),
            (row, "label", "Verified identical bytes"),
            (email["provenance"], "method_version", "2"),
        ):
            previous = obj[key]
            obj[key] = bad
            with self.subTest(field=key), self.assertRaises(GraphError):
                validate_files(graph, self.open_file)
            obj[key] = previous

    def test_replay_is_bounded_deduplicated_and_handles_archived_history(self):
        source = self.email("reply", reply("reply", "absent"))
        for _ in range(2):
            self.check_run(self.start(source))
        set_evidence_archive(
            self.case.owner, self.case.pk, "document", source.pk, archived=True
        )
        graph, _ = capture(self.case)
        with patch(
            "document.analysis.references.run_parser", wraps=run_parser
        ) as reader:
            validate_files(graph, self.open_file)
            reader.assert_called_once()
        with DiskRecords.open(16 * 1024**2) as records:
            large, _ = capture(self.case, records=records)
            validate_files(large, self.open_file)
        for name in ("MAX_REFERENCE_FILES", "MAX_REFERENCE_BYTES", "REFERENCE_SECONDS"):
            with (
                self.subTest(name=name),
                patch("cases.transfer_validation." + name, 0),
                self.assertRaises(TransferError) as limited,
            ):
                validate_files(graph, self.open_file)
            self.assertEqual(limited.exception.code, "reference_limit")
        with self.assertRaises(GraphError):
            validate_files(graph, lambda key: BytesIO(b"changed"))
        graph["records"]["document.documentevidence"] = []
        validate_files(
            graph, lambda key: self.fail("Missing sources remain unavailable")
        )

    def test_identical_bytes_do_not_erase_a_disagreement_with_the_inventory(self):
        report = self.document("first.pdf", pdf_bytes("Exhibit A"))
        export = self.document("list.csv", iped_csv(iped_row("A", md5="c" * 32)))
        supplied = self.document("photo.txt", b"data")
        copy = self.document("copy.txt", b"data")
        params = self.parameters(
            report, export, reference=source_id(selection(supplied)), reference_row=2
        )
        run = self.start(report, export, supplied, copy, parameters=params)
        _, row = self.check_run(run)
        self.assertEqual(row["label"], "File conflict")
        self.assertTrue(row["anchors"][2]["identical_bytes"])
        self.login("viewer")
        self.assertContains(
            self.client.get(self.urls(run)[0]), "Identical to supplied bytes"
        )

    def test_prepared_reference_retry_defers_storage_to_the_worker(self):
        run = self.start(*self.seven()[2:4])
        with patch("core.analysis.source_resolution.original_exists") as probe:
            retry, created = retry_run(
                self.case.owner, self.case, run, submission_id=uuid4(), prepared=True
            )
            self.assertTrue(created)
            probe.assert_not_called()
        self.assertEqual(retry.inputs, run.inputs)
        self.check_run(retry)

    def test_reference_review_checks_storage_only_inside_the_reserved_slot(self):
        run = self.start(*self.seven()[2:4])
        self.check_run(run)
        self.login("owner")
        detail, download = self.urls(run)
        with patch("core.analysis.source_resolution.original_exists") as probe:
            for url in (detail, download):
                with self.subTest(url=url):
                    probe.reset_mock()
                    self.assertEqual(self.client.get(url).status_code, 200)
                    probe.assert_not_called()
            with patch(
                "document.analysis.references.reserve_request", return_value=False
            ):
                for url in (detail, download):
                    with self.subTest(url=url, limited=True):
                        probe.reset_mock()
                        self.assertEqual(self.client.get(url).status_code, 429)
                        probe.assert_not_called()
                probe.reset_mock()
                self.assertEqual(
                    retry_analysis(self.case.owner, self.case.pk, run.pk)[2],
                    "reference_review_rate_limit",
                )
                probe.assert_not_called()
            with patch(
                "document.analysis.references.verify_file_contents",
                wraps=verify_file_contents,
            ) as verify:
                retry, created, error = retry_analysis(
                    self.case.owner, self.case.pk, run.pk
                )
            self.assertTrue(created, error)
            self.assertEqual(retry.inputs, run.inputs)
            self.assertEqual(verify.call_count, len(run.inputs))
            probe.assert_not_called()

    def test_inspection_reserves_one_slot_and_budget_and_lists_do_not_hash(self):
        run = self.start(*self.seven()[2:4])
        self.check_run(run)
        self.login("owner")
        mark = reverse("core:important:mark_finding", args=[self.case.pk, run.pk, 0])
        listing = reverse("core:important:list", args=[self.case.pk])
        detail, download = self.urls(run)
        with patch(
            "document.analysis.references.verify_file_contents",
            wraps=verify_file_contents,
        ) as verify:
            self.assertEqual(
                self.client.post(mark, {"action": "mark"}).status_code, 302
            )
            self.assertContains(self.client.get(listing), "No match in selection")
            verify.assert_not_called()
            self.assertContains(self.client.get(detail), "No match in selection")
            first, second = verify.call_args_list
            self.assertIsNotNone(first.kwargs["deadline"])
            self.assertEqual(first.kwargs["deadline"], second.kwargs["deadline"])
        with (
            patch("document.analysis.references.reserve_request", return_value=False),
            patch("document.analysis.references.verify_file_contents") as verify,
        ):
            for url in (detail, download):
                response = self.client.get(url)
                self.assertContains(response, "Try again in a minute", status_code=429)
                self.assertEqual(response["Retry-After"], "60")
                self.assertNotIn(b"absent@test", response.content)
            self.assertEqual(
                retry_analysis(self.case.owner, self.case.pk, run.pk)[2],
                "reference_review_rate_limit",
            )
            verify.assert_not_called()
        with patch(
            "document.analysis.references.preview_slot",
            side_effect=AnalysisError("preview_busy"),
        ):
            self.assertContains(
                self.client.get(detail), "Try again shortly", status_code=503
            )
            self.assertEqual(self.client.get(download).status_code, 503)
        self.assertFalse(AnalysisRun.objects.filter(previous_run=run).exists())
