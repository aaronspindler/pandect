"""Source browsing seeks database cursors rather than counting the whole case."""

from hashlib import sha256
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.http import Http404
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from core.analysis.forms import analysis_form
from core.analysis.source_picker import source_choices
from core.analysis.source_selection import snapshot_source_references
from core.analysis.sources import selection
from core.models import AnalysisResult, AnalysisRun
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from geo.models import LocationEvidence
from phone.models import CallEvidenceAttachment, PhoneCallEvidence
from text.models import TextEvidence


class SourceCursorTests(EvidenceViewTestMixin, TestCase):
    def test_retaining_and_freezing_500_originals_is_bounded_by_kind(self):
        body = "Synthetic original"
        TextEvidence.objects.bulk_create(
            [
                TextEvidence(
                    case=self.case,
                    uploaded_by=self.users["owner"],
                    title=f"Source {i}",
                    body=body,
                    sha256=sha256(body.encode()).hexdigest(),
                )
                for i in range(525)
            ]
        )
        rows = list(
            TextEvidence.objects.filter(case=self.case).order_by("created_at", "-pk")[
                :500
            ]
        )
        selected = [f"text:{row.pk}" for row in rows]
        with self.assertNumQueries(2) as queries:
            page = source_choices(self.case, "entities", selected=selected)
        self.assertFalse(set(dict(page)).intersection(selected))
        self.assertEqual([token for token, _ in page.retained], selected)
        for (_, caption), row in zip(page.retained, rows, strict=True):
            self.assertTrue(caption.endswith(f" · {row.title}"))
        self.assertFalse(any('"body"' in q["sql"] for q in queries))

        with self.assertNumQueries(1) as queries:
            snapshots = snapshot_source_references(
                self.case, [selection(token) for token in selected]
            )
        self.assertEqual(
            [entry["evidence_id"] for entry in snapshots], [str(row.pk) for row in rows]
        )
        self.assertFalse(any('"body"' in q["sql"] for q in queries))

    def test_selection_lookup_rechecks_scope_and_preserves_first_seen_order(self):
        first, second = self.text(), self.text()
        foreign = TextEvidence.objects.create(
            case=self.other_case,
            uploaded_by=self.users["outsider"],
            title="Foreign",
            body="Outside",
        )
        chosen = [f"text:{row.pk}" for row in (first, foreign, first, second)]
        chosen.extend(
            ["text:bad", f"text:{uuid4()}", f"text:{first.pk}:-", "unknown:value"]
        )
        page = source_choices(
            self.case, "entities", query="no matches", selected=chosen
        )
        self.assertEqual([value for value, _ in page.retained], [chosen[0], chosen[3]])
        focused = source_choices(
            self.case, "entities", selected=chosen, evidence=("text", first)
        )
        self.assertEqual([value for value, _ in focused.retained], [chosen[0]])
        with self.assertRaises(Http404):
            snapshot_source_references(self.case, [selection(t) for t in chosen[:2]])
        with self.assertRaises(ValidationError):
            snapshot_source_references(self.case, [selection(chosen[0])] * 2)

    def test_large_location_case_loads_only_one_page_and_lookahead(self):
        LocationEvidence.objects.bulk_create(
            [
                LocationEvidence(
                    case=self.case,
                    uploaded_by=self.users["owner"],
                    title=f"Address {number}",
                    address="Synthetic address",
                    sha256="0" * 64,
                )
                for number in range(1003)
            ]
        )
        with CaptureQueriesContext(connection) as queries:
            first = source_choices(self.case, "location_quality")
        self.assertEqual(len(first), 25)
        self.assertTrue(first.has_next())
        self.assertLess(len(queries), 35)
        with CaptureQueriesContext(connection) as queries:
            second = source_choices(
                self.case, "location_quality", page=2, cursor=first.after
            )
        self.assertEqual(len(second), 25)
        self.assertLess(len(queries), 35)
        self.assertTrue(set(dict(first)).isdisjoint(dict(second)))
        with CaptureQueriesContext(connection) as queries:
            previous = source_choices(
                self.case, "location_quality", cursor=second.before, reverse=True
            )
        self.assertEqual(list(previous), list(first))
        self.assertLess(len(queries), 35)

    def test_every_retained_version_remains_reachable_in_both_directions(self):
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Retained source",
            file=SimpleUploadedFile("source.txt", b"Synthetic retained text."),
        )
        for _ in range(34):
            run = AnalysisRun.objects.create(
                case=self.case,
                requested_by=self.users["owner"],
                operation="native_text",
                status="complete",
                inputs=[
                    {
                        "kind": "document",
                        "evidence_id": str(document.pk),
                        "id": "synthetic-source",
                    }
                ],
            )
            AnalysisResult.objects.create(case=self.case, run=run, data={"items": []})
        first = source_choices(self.case, "entities", evidence=("document", document))
        second = source_choices(
            self.case,
            "entities",
            evidence=("document", document),
            page=2,
            cursor=first.after,
        )
        self.assertEqual(len(first), 25)
        self.assertEqual(len(second), 10)
        self.assertFalse(second.has_next())
        self.assertEqual(len(set(dict(first)) | set(dict(second))), 35)
        previous = source_choices(
            self.case,
            "entities",
            evidence=("document", document),
            cursor=second.before,
            reverse=True,
        )
        self.assertEqual(list(previous), list(first))
        selected = second[-1][0]
        form = analysis_form(
            {"operation": "entities", "sources": [selected]},
            case=self.case,
            operation="entities",
            evidence=("document", document),
        )
        self.assertIn(selected, dict(form.fields["sources"].choices))
        self.assertEqual(form.retained_sources[0][0], selected)

    def test_empty_calls_are_skipped_in_sql_for_audio_source_choices(self):
        PhoneCallEvidence.objects.bulk_create(
            [
                PhoneCallEvidence(
                    case=self.case,
                    uploaded_by=self.users["owner"],
                    sender=self.person,
                    recipient=self.person,
                    title="Metadata-only call",
                    sha256="0" * 64,
                )
                for _ in range(1003)
            ]
        )
        call = PhoneCallEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            sender=self.person,
            recipient=self.person,
            title="Call with audio",
        )
        attachment = CallEvidenceAttachment.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            phone_call=call,
            file=SimpleUploadedFile("audio.wav", b"Synthetic retained bytes."),
        )
        with CaptureQueriesContext(connection) as queries:
            choices = source_choices(self.case, "audio_metadata")
        self.assertEqual(
            [value for value, _ in choices], [f"phone-call:{call.pk}:{attachment.pk}"]
        )
        self.assertLess(len(queries), 10)

    def test_unreviewed_geocode_history_is_skipped_in_the_database(self):
        location = LocationEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Address",
            address="Synthetic address",
        )
        runs = AnalysisRun.objects.bulk_create(
            [
                AnalysisRun(
                    case=self.case,
                    requested_by=self.users["owner"],
                    operation="geocode_locations",
                    status="complete",
                    inputs=[
                        {
                            "kind": "location",
                            "evidence_id": str(location.pk),
                            "id": "source",
                        }
                    ],
                )
                for _ in range(503)
            ]
        )
        AnalysisResult.objects.bulk_create(
            [
                AnalysisResult(case=self.case, run=run, data={"items": []})
                for run in runs
            ]
        )
        with CaptureQueriesContext(connection) as queries:
            choices = source_choices(self.case, "location_quality")
        self.assertEqual(len(choices), 1)
        self.assertLess(len(queries), 10)

    def test_call_addition_cursors_cross_kinds_and_preserve_previous_page(self):
        self.text()
        call = PhoneCallEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            sender=self.person,
            recipient=self.person,
            title="Call transcripts",
        )
        additions = [
            CallEvidenceAttachment.objects.create(
                case=self.case,
                uploaded_by=self.users["owner"],
                phone_call=call,
                transcript=f"Synthetic transcript {number}",
            )
            for number in range(35)
        ]
        first = source_choices(self.case, "entities")
        second = source_choices(self.case, "entities", cursor=first.after, page=2)
        self.assertEqual(len(first) + len(second), 37)
        self.assertFalse(second.has_next())
        all_values = set(dict(first)) | set(dict(second))
        self.assertTrue(
            {f"phone-call:{call.pk}:{addition.pk}" for addition in additions}
            <= all_values
        )
        previous = source_choices(
            self.case, "entities", cursor=second.before, reverse=True
        )
        self.assertEqual(list(previous), list(first))
