"""Bounded, offline review of one supplied full submission and its exact original."""

import json
from pathlib import Path
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from cases.models import CaseMembership
from core.analysis.errors import AnalysisError
from core.evidence.retention import set_evidence_archive
from core.models import AnalysisRun
from core.parsers import run_parser
from core.storage import open_private_file
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from document.tests.assemblyline_fixtures import (
    CHILD,
    EXTRA,
    FIRST,
    OPEN,
    ORIGINAL,
    ROOT,
    SECOND,
    submission,
)


def inspect(report):
    content = report if isinstance(report, bytes) else json.dumps(report).encode()
    return run_parser("assemblyline", content)


class ReportParserTests(SimpleTestCase):
    def test_service_rows_keep_disagreements_and_exact_file_references(self):
        result = inspect(submission())
        self.assertEqual(result["root"], ROOT)
        self.assertEqual(result["sid"], "synthetic-pier-702")
        self.assertEqual(result["excluded"], ["Optical"])
        self.assertEqual(result["gaps"], [])
        self.assertEqual([item["digest"] for item in result["files"]], [ROOT, CHILD])
        self.assertEqual(
            result["files"][1]["path"],
            f"/api_response/file_tree/{ROOT}/children/{CHILD}",
        )
        self.assertEqual(result["files"][1]["services"], ["Print", "Ledger"])
        parent, first, second = result["observations"]
        self.assertEqual(first["digest"], CHILD)
        self.assertEqual(first["path"], f"/api_response/results/{FIRST}")
        self.assertEqual(first["titles"], ["Signature reported"])
        self.assertEqual(second["titles"], ["No signature reported"])
        self.assertEqual(parent["outputs"][0]["kind"], "Extracted")
        self.assertEqual(parent["outputs"][0]["digest"], CHILD)
        self.assertEqual(parent["outputs"][1]["kind"], "Supplementary")
        self.assertEqual(parent["outputs"][1]["digest"], EXTRA)
        self.assertEqual(parent["outputs"][1]["path"], "response/supplementary/0")

    def test_a_single_unambiguous_root_is_required_even_if_a_child_matches(self):
        for files in (
            [],
            [{}],
            [{"sha256": "A"}],
            [{"sha256": ROOT}] * 2,
            [{"sha256": ROOT}, {"sha256": CHILD}],
            [{"sha256": CHILD}],
        ):
            report = submission()
            report["api_response"]["files"] = files
            with self.subTest(files=files):
                result = inspect(report)
                self.assertFalse(result.get("root"))
                self.assertNotIn("observations", result)

    def test_conflicting_child_metadata_withholds_the_edge_and_its_subtree(self):
        report = submission()
        data = report["api_response"]
        children = data["file_tree"][ROOT]["children"]
        children[CHILD]["children"][EXTRA] = {
            "sha256": EXTRA,
            "truncated": False,
            "children": {},
        }
        data["file_infos"][CHILD]["sha256"] = EXTRA
        checked = inspect(report)
        self.assertEqual([file["digest"] for file in checked["files"]], [ROOT])
        parent, first, second = checked["observations"]
        self.assertIsNone(parent["outputs"][0]["number"])
        self.assertIsNone(first["number"])
        self.assertIsNone(second["number"])
        gaps = " ".join(checked["gaps"])
        self.assertIn(f"/api_response/file_infos/{CHILD}", gaps)
        self.assertIn(f"/api_response/file_tree/{ROOT}/children/{CHILD}", gaps)
        self.assertIn(f"/api_response/results/{OPEN}/response/extracted/0", gaps)

    def test_unknown_digests_do_not_make_two_outputs_duplicates(self):
        report = submission()
        response = report["api_response"]["results"][OPEN]["response"]
        response["extracted"] = [{"name": "One"}, {"name": "Two", "sha256": "invalid"}]
        checked = inspect(report)
        gaps = " ".join(checked["gaps"])
        self.assertNotIn("Repeated output", gaps)
        outputs = checked["observations"][0]["outputs"]
        for i, name in enumerate(("One", "Two")):
            self.assertEqual(outputs[i]["name"], name)
            self.assertIsNone(outputs[i]["number"])
            self.assertIn(f"/api_response/results/{OPEN}/response/extracted/{i}", gaps)

    def test_partial_tree_does_not_create_a_path_or_attribute_a_missing_service(self):
        report = submission()
        data = report["api_response"]
        node = data["file_tree"][ROOT]
        node["children"] = {}
        node["truncated"] = True
        data["missing_file_keys"] = [CHILD]
        data["missing_result_keys"] = [SECOND]
        data["results"].pop(SECOND)
        data["results"][FIRST]["partial"] = True
        data["results"][OPEN]["response"].pop("service_version")
        data["state"] = "submitted"
        data.pop("times")
        data.pop("sid")
        result = inspect(report)
        self.assertEqual(result["root"], ROOT)
        self.assertFalse(result["sid"])
        self.assertFalse(result["completed"])
        self.assertEqual(len(result["files"]), 1)
        self.assertIsNone(result["observations"][0]["version"])
        self.assertIsNone(result["observations"][1]["number"])
        self.assertTrue(result["observations"][1]["partial"])
        gaps = " ".join(result["gaps"])
        for label in (
            "Truncated",
            "missing_result_keys",
            "missing_file_keys",
            "Unresolved",
            "Service version",
            "Submission incomplete",
        ):
            self.assertIn(label, gaps)

    def test_service_errors_do_not_count_as_a_success_or_a_clean_result(self):
        report = submission()
        data = report["api_response"]
        data["results"] = {}
        error_key = f"{CHILD}.Print.v3_0.c0.e20"
        data["errors"][error_key] = {
            "type": "SERVICE BUSY",
            "sha256": CHILD,
            "response": {
                "service_name": "Print",
                "service_version": "3.0",
                "status": "FAIL_RECOVERABLE",
                "message": "private diagnostic",
            },
        }
        data["error_count"] = 2
        data["missing_error_keys"] = ["absent"]
        result = inspect(report)
        self.assertFalse(result["files"][1]["services"])
        self.assertEqual(result["observations"][0]["error"], "SERVICE BUSY")
        self.assertIn("missing_error_keys", " ".join(result["gaps"]))
        self.assertNotIn("private diagnostic", json.dumps(result))

    def test_withhold_wrong_cache_key_and_kind_but_accept_an_empty_result(self):
        report = submission()
        data = report["api_response"]
        rows = data["results"]
        rows[FIRST + ".e"] = rows.pop(FIRST)
        rows[FIRST + ".e"]["result"]["sections"] = []
        rows[FIRST + ".e20"] = rows[FIRST + ".e"]
        rows[SECOND.replace(".c0", ".other")] = rows.pop(SECOND)
        rows[OPEN + ".e"] = rows.pop(OPEN)
        data["errors"][OPEN] = rows[OPEN + ".e"]
        checked = inspect(report)
        self.assertEqual(checked["results"], 2)
        self.assertEqual(checked["errors"], 0)
        self.assertEqual(checked["files"][1]["services"], ["Print"])
        self.assertIn("Content conflicts", " ".join(checked["gaps"]))
        self.assertEqual(" ".join(checked["gaps"]).count("Conflicting"), 3)

    def test_repeated_or_cyclic_paths_and_conflicting_service_keys(self):
        report = submission()
        data = report["api_response"]
        data["file_tree"][ROOT]["children"][CHILD]["children"][ROOT] = {
            "sha256": ROOT,
            "children": {},
            "truncated": True,
        }
        data["results"][FIRST]["sha256"] = ROOT
        data["results"][OPEN]["response"]["extracted"] *= 2
        data["results"][SECOND]["response"]["service_name"] = "Different"
        result = inspect(report)
        gaps = " ".join(result["gaps"])
        for label in ("Cycle", "Repeated", "Conflicting"):
            self.assertIn(label, gaps)
        self.assertEqual(result["files"][0]["services"], ["Envelope"])
        self.assertEqual(result["files"][1]["services"], [])
        self.assertEqual(len(result["observations"]), 1)

    def test_root_metadata_conflict_and_missing_fields_remain_visible(self):
        sample = submission()
        data = sample["api_response"]
        data["file_infos"][ROOT]["sha256"] = CHILD
        self.assertNotIn("root", inspect(sample))
        data.pop("file_infos")
        data["results"][SECOND]["response"].pop("service_name")
        data["results"][SECOND].pop("created")
        data["results"][OPEN]["drop_file"] = True
        checked = inspect(sample)
        self.assertIsNone(checked["observations"][2]["name"])
        self.assertIsNone(checked["observations"][2]["created"])
        self.assertTrue(checked["observations"][0]["stopped"])
        self.assertIn("Service name missing", " ".join(checked["gaps"]))
        self.assertEqual(checked["files"][1]["services"], ["Print"])
        self.assertEqual(checked["files"][1]["parent"], 1)
        self.assertEqual(checked["observations"][0]["outputs"][0]["number"], 2)
        self.assertIsNone(checked["observations"][0]["outputs"][1]["number"])

    def test_report_and_display_limits_reject_excess_without_partial_rows(self):
        raw = json.dumps(submission()).encode()
        self.assertEqual(inspect(raw.ljust(1_048_576))["root"], ROOT)
        report = submission()
        response = report["api_response"]["results"][FIRST]
        response["result"]["sections"] = [{"title_text": "x"}] * 100
        self.assertEqual(len(inspect(report)["observations"][1]["titles"]), 100)
        response["result"]["sections"].append({})
        with self.assertRaisesMessage(AnalysisError, "report_limit"):
            inspect(report)
        response["result"]["sections"] = [{"title_text": "x" * 513}]
        with self.assertRaisesMessage(AnalysisError, "report_limit"):
            inspect(report)
        response["result"]["sections"] = [{"title_text": "x"}] * 100
        for record in report["api_response"]["results"].values():
            record["response"]["supplementary"] = [{"sha256": EXTRA}] * 100
        with self.assertRaisesMessage(AnalysisError, "report_limit"):
            inspect(report)

    def test_version_envelope_duplicate_keys_and_resource_bounds_fail_closed(self):
        for change in (
            {"api_server_version": "5.0.0.stable1"},
            {"api_error_message": "denied"},
            {"api_status_code": 404},
            {"api_response": {"files": [{"sha256": ROOT}], "results": [FIRST]}},
        ):
            with self.subTest(change=change), self.assertRaises(AnalysisError):
                inspect(submission() | change)
        raw = json.dumps(submission()).encode()
        for content in (
            b"{" + b'"api_response":null,' + raw[1:],
            b'{"a":{"file": 1, "file": 2}}',
            b"[]",
            b"{",
            b'{"n":NaN}',
            b"[" * 2000 + b"]" * 2000,
            b"\xff",
            raw + b" " * 1_048_576,
            submission() | {"ignored": [0] * 12_001},
            submission() | {"ignored": json.loads("[" * 25 + "]" * 25)},
        ):
            with self.assertRaises(AnalysisError):
                inspect(content)


class ReportViewTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.login("viewer")
        self.original = self.document("Supply list", ORIGINAL, "supplies.txt")
        self.report = self.document("Field report", json.dumps(submission()).encode())
        self.url_report = self.picker(self.report)

    def document(self, title, content, name="supplies.json", case=None):
        return DocumentEvidence.objects.create(
            case=case or self.case,
            uploaded_by=self.users["owner"],
            title=title,
            file=SimpleUploadedFile(name, content),
        )

    def picker(self, report):
        return reverse("core:evidence:assemblyline", args=[self.case.pk, report.pk])

    def read(self):
        return self.client.get(self.url_report, {"original": self.original.pk})

    def test_preview_rechecks_both_originals_without_publishing_anything(self):
        report_url = self.url("detail", self.report, kind="document")
        self.assertContains(self.client.get(report_url), self.url_report)
        self.assertNotContains(
            self.client.get(self.url("detail", self.original, kind="document")),
            "Review Assemblyline report",
        )
        self.assertContains(self.client.get(self.url_report), "Supply list")
        before = DocumentEvidence.objects.count(), AnalysisRun.objects.count()
        self.case.external_ai_enabled = False
        self.case.save(update_fields=["external_ai_enabled"])
        with (
            self.settings(PANDECT_AIRGAP=True),
            patch(
                "core.analysis.gateway.GatewayClient.infer",
                side_effect=AssertionError("Unexpected external request"),
            ),
        ):
            for role in ("owner", "editor", "viewer"):
                self.login(role)
                result = self.read()
                self.assertContains(result, "Root checksum matches")
                self.assertIn("no-store", result.headers["Cache-Control"])
                for label in (
                    "4.6.0.stable1",
                    "synthetic-pier-702",
                    "2026-08-03T17:23:07Z",
                    "2026-08-03T17:23:28Z",
                    "2026-08-03T17:24:01Z",
                    "Signature reported",
                    "No signature reported",
                    "2.1",
                    "Optical",
                    "Extracted",
                    "Supplementary",
                    "viewer.txt",
                    "/api_response/files/0/sha256",
                    ROOT,
                    self.report.sha256,
                    CHILD,
                    EXTRA,
                ):
                    self.assertContains(result, label)
                self.assertNotContains(result, self.report.file.name)
                self.assertContains(result, "source_return=")
        self.assertEqual(
            before, (DocumentEvidence.objects.count(), AnalysisRun.objects.count())
        )
        for item, expected in (
            (self.original, ORIGINAL),
            (self.report, json.dumps(submission()).encode()),
        ):
            download = self.client.get(self.url("download", item, kind="document"))
            self.assertEqual(b"".join(download.streaming_content), expected)

    def test_picker_is_local_paged_and_excludes_itself_and_archived_records(self):
        for index in range(17):
            self.document(f"Batch {index}", b"other", f"receipt-{index}.txt")
        self.assertContains(
            self.client.get(self.url_report, {"page": 2}), "Supply list"
        )
        filtered = self.client.get(self.url_report, {"q": "receipt-11"})
        self.assertContains(filtered, "Batch 11")
        self.assertNotContains(filtered, "Batch 10")
        self.assertContains(
            self.client.get(self.url_report, {"q": "supplies.json"}),
            "No matching documents",
        )
        self.assertEqual(
            self.client.get(
                self.url_report, {"original": [self.original.pk, self.original.pk]}
            ).status_code,
            404,
        )
        set_evidence_archive(
            self.users["owner"],
            self.case.pk,
            "document",
            self.original.pk,
            archived=True,
        )
        self.assertContains(
            self.client.get(self.url_report, {"q": "Supply list"}),
            "No matching documents",
        )
        self.assertNotContains(self.client.get(self.url_report), "Supply list")

    def test_unresolved_child_observations_remain_visible_without_file_links(self):
        sample = submission()
        data = sample["api_response"]
        data["file_infos"][CHILD]["sha256"] = ROOT
        data["files"][0].pop("size")
        report = self.document("Child identity", json.dumps(sample).encode())
        page = self.client.get(self.picker(report), {"original": self.original.pk})
        self.assertContains(page, "Root checksum matches")
        self.assertContains(page, "Reported size missing or invalid")
        self.assertContains(page, "Conflicting metadata")
        self.assertContains(page, "Signature reported")
        self.assertContains(page, "Unresolved input", count=2)
        self.assertContains(page, "enclosure.txt")
        self.assertNotContains(page, 'href="#report-file-2"')

    def test_size_claim_and_stopped_service_are_not_silently_accepted(self):
        sample = submission()
        data = sample["api_response"]
        data["files"][0]["size"] = len(ORIGINAL) + 1
        data["results"][OPEN]["drop_file"] = True
        doc = self.document("Size disagreement", json.dumps(sample).encode())
        page = self.client.get(self.picker(doc), {"original": self.original.pk})
        self.assertContains(page, "reported root size differs")
        self.assertContains(page, f"Reported size {len(ORIGINAL) + 1} bytes")
        self.assertContains(page, f"Verified document {len(ORIGINAL)} bytes")
        self.assertContains(page, "/api_response/files/0/size")
        self.assertContains(page, "stopping further stages")
        self.assertContains(page, 'href="#report-file-2"')

    def test_case_archive_and_role_checks_happen_before_storage_access(self):
        foreign = self.document("Unrelated", ORIGINAL, case=self.other_case)
        self.assertNotContains(self.client.get(self.url_report), "Unrelated")
        with patch("document.report_review.read_source") as read:
            for item in (self.report.pk, foreign.pk, "not-an-id", ""):
                self.assertEqual(
                    self.client.get(self.url_report, {"original": item}).status_code,
                    404,
                )
            self.assertEqual(self.client.get(self.picker(foreign)).status_code, 404)
            self.assertEqual(self.client.post(self.url_report).status_code, 405)
            self.login("outsider")
            self.assertEqual(self.read().status_code, 404)
            self.login("editor")
            for item in (self.original, self.report):
                set_evidence_archive(
                    self.users["owner"],
                    self.case.pk,
                    "document",
                    item.pk,
                    archived=True,
                )
                self.assertEqual(self.read().status_code, 404)
                set_evidence_archive(
                    self.users["owner"],
                    self.case.pk,
                    "document",
                    item.pk,
                    archived=False,
                )
            read.assert_not_called()

    def test_archive_or_revocation_during_the_read_withholds_results(self):
        def interrupt(*args):
            set_evidence_archive(
                self.users["owner"],
                self.case.pk,
                "document",
                self.original.pk,
                archived=True,
            )
            return inspect(submission())

        with patch("document.report_review.run_parser", side_effect=interrupt):
            page = self.read()
        self.assertEqual(page.status_code, 409)
        self.assertNotIn("Signature reported", page.text)
        self.assertNotIn("Supply list", page.text)
        set_evidence_archive(
            self.users["owner"],
            self.case.pk,
            "document",
            self.original.pk,
            archived=False,
        )
        self.assertContains(self.read(), "Root checksum matches")

        def revoke(*args):
            CaseMembership.objects.filter(
                case=self.case, user=self.users["viewer"]
            ).delete()
            return inspect(submission())

        with patch("document.report_review.run_parser", side_effect=revoke):
            denied = self.read()
        self.assertEqual(denied.status_code, 404)
        self.assertNotIn("Signature reported", denied.text)

    def test_mismatch_child_only_and_ambiguous_root_never_attach_observations(self):
        child = self.document("Enclosure", b"Synthetic enclosure")
        self.assertEqual(child.sha256, CHILD)
        mismatch = self.client.get(self.url_report, {"original": child.pk})
        self.assertContains(mismatch, "Different root checksum")
        self.assertNotContains(mismatch, "Signature reported")
        report = submission()
        report["api_response"]["files"] *= 2
        ambiguous = self.document("Ambiguous", json.dumps(report).encode())
        unknown = self.client.get(
            self.picker(ambiguous), {"original": self.original.pk}
        )
        self.assertContains(unknown, "Root unresolved")
        self.assertNotContains(unknown, "Signature reported")

    def test_partial_observations_remain_inert(self):
        report = submission()
        data = report["api_response"]
        data["file_tree"][ROOT]["truncated"] = True
        data["results"][FIRST]["result"]["sections"][0].update(
            title_text='<a href="https://ignored.invalid">Reported note</a>',
            body="sensitive body",
        )
        decorated = self.document("Partial", json.dumps(report).encode())
        response = self.client.get(
            self.picker(decorated), {"original": self.original.pk}
        )
        self.assertContains(response, "Coverage gaps")
        self.assertContains(response, "Truncated")
        self.assertContains(response, "&lt;a href=")
        self.assertNotContains(response, 'href="https://ignored.invalid"')
        self.assertNotContains(response, "sensitive body")

    def test_size_busy_failure_and_throttling_never_show_stale_results(self):
        too_big = self.document("Over limit", b" " * 1_048_577)
        with patch("document.report_review.run_parser") as parse:
            page = self.client.get(self.picker(too_big), {"original": self.original.pk})
            self.assertContains(page, "1 MiB", status_code=422)
            parse.assert_not_called()
        with patch(
            "document.report_review.run_parser",
            side_effect=AnalysisError("parser_unavailable"),
        ):
            self.assertEqual(self.read().status_code, 503)
        with patch(
            "document.report_review.verify_file_contents",
            side_effect=AnalysisError("preview_busy"),
        ):
            self.assertEqual(self.read().status_code, 503)
        self.assertContains(self.read(), "Root checksum matches")
        with self.settings(ACCOUNT_RATE_LIMITS={"assemblyline_review": "1/m/user"}):
            self.login("editor")
            self.assertContains(self.read(), "Root checksum matches")
            with patch("document.report_review.read_source") as read:
                self.assertEqual(self.read().status_code, 429)
                read.assert_not_called()

    def test_offline_success_and_failure_make_no_network_requests(self):
        invalid = self.document("Damaged", b'{"api_response":')
        with (
            self.settings(PANDECT_AIRGAP=True),
            patch(
                "socket.socket.connect",
                side_effect=AssertionError("Unexpected connection"),
            ) as connect,
            patch(
                "socket.getaddrinfo",
                side_effect=AssertionError("Unexpected DNS lookup"),
            ) as lookup,
        ):
            self.assertContains(self.read(), "Root checksum matches")
            self.assertEqual(
                self.client.get(
                    self.picker(invalid), {"original": self.original.pk}
                ).status_code,
                422,
            )
            connect.assert_not_called()
            lookup.assert_not_called()

    def test_both_storage_reads_share_one_deadline(self):
        with patch("core.storage.open_private_file", wraps=open_private_file) as opened:
            self.assertContains(self.read(), "Root checksum matches")
        self.assertEqual(
            [c.args[0] for c in opened.call_args_list], [self.report, self.original]
        )
        report, original = opened.call_args_list
        self.assertIsNotNone(report.kwargs["deadline"])
        self.assertEqual(report.kwargs["deadline"], original.kwargs["deadline"])

    def test_verify_the_bytes_for_each_comparison(self):
        for item in (self.report, self.original):
            path = Path(item.file.path)
            content = path.read_bytes()
            path.write_bytes(b"x" * len(content))
            failed = self.read()
            self.assertEqual(failed.status_code, 409)
            self.assertNotIn("Root checksum matches", failed.text)
            self.assertNotIn("Signature reported", failed.text)
            path.write_bytes(content)
        self.assertContains(self.read(), "Root checksum matches")
