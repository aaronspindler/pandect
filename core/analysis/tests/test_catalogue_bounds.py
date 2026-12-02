"""Synthetic worst-case page: 25 independent runs with 500 file inputs each."""

import hashlib
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4

from django.core.files.storage import FileSystemStorage
from django.db import connection
from django.http import QueryDict
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from core.analysis.catalogue import catalogue_page, project_result
from core.models import AnalysisResult, AnalysisRun
from core.storage import original_upload_path
from core.tests.testing import EvidenceTestMixin
from image.models import ImageEvidence


class CatalogueBoundsTests(EvidenceTestMixin, TestCase):
    def test_maximum_file_backed_page_has_bounded_queries_and_checks(self):
        checksum = hashlib.sha256(b"synthetic").hexdigest()
        filename = "catalogue-fixture.bin"
        key = original_upload_path(ImageEvidence(case=self.case), filename)
        fixture = self.media_root / key
        fixture.parent.mkdir(parents=True)
        fixture.write_bytes(b"synthetic")
        for _ in range(25):
            originals = ImageEvidence.objects.bulk_create(
                [
                    ImageEvidence(
                        case=self.case,
                        uploaded_by=self.owner,
                        title="Synthetic original",
                        file=key,
                        original_filename=filename,
                        byte_size=9,
                        sha256=checksum,
                    )
                    for _ in range(500)
                ]
            )
            inputs = [
                {
                    "id": str(uuid4()),
                    "kind": "image",
                    "evidence_id": str(item.pk),
                    "sha256": checksum,
                    "attachment_id": None,
                    "result_id": None,
                }
                for item in originals
            ]
            run = AnalysisRun.objects.create(
                case=self.case,
                requested_by=self.owner,
                operation="plate_ocr",
                method_version="1",
                status="complete",
                inputs=inputs,
            )
            result = AnalysisResult.objects.create(
                case=self.case,
                run=run,
                data={
                    "items": [
                        {
                            "label": "Possible plate · region 1",
                            "text": "ABC123",
                            "source_ids": [inputs[0]["id"]],
                        }
                    ],
                },
            )
            project_result(result)
        exists = FileSystemStorage.exists
        for query, query_limit in (("", 32), ("sort=value", 35)):
            with (
                self.subTest(query=query),
                patch.object(
                    FileSystemStorage, "exists", autospec=True, side_effect=exists
                ) as checks,
                CaptureQueriesContext(connection) as queries,
            ):
                started = perf_counter()
                page = catalogue_page(self.case, QueryDict(query))
                duration = perf_counter() - started
                self.assertEqual(len(page["rows"]), 25)
                self.assertTrue(all(not row["unavailable"] for row in page["rows"]))
                # Each row cites one file, and all those files share a key.
                self.assertEqual(checks.call_count, 1)
                self.assertLessEqual(len(queries), query_limit)
                self.assertFalse(
                    any('"core_analysisresult"."data"' in q["sql"] for q in queries)
                )
                print(
                    f"Catalogue maximum page ({query or 'newest'}): {duration:.3f}s, "
                    f"{len(queries)} SQL queries, {checks.call_count} local file checks"
                )
        with (
            override_settings(PANDECT_MEDIA_BACKEND="r2"),
            patch.object(FileSystemStorage, "exists") as checks,
        ):
            page = catalogue_page(self.case, QueryDict())
        self.assertTrue(all(not row["unavailable"] for row in page["rows"]))
        checks.assert_not_called()
