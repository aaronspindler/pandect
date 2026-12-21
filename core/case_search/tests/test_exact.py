from unittest.mock import patch
from uuid import uuid4

from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import Http404
from django.test import TestCase
from django.utils import timezone

from cases.models import CaseMembership
from core.analysis.source_selection import snapshot_sources
from core.case_search import exact, material
from core.evidence_chat import corpus
from core.evidence_chat.checkpoints import source_row
from core.models import (
    AnalysisResult,
    AnalysisRun,
    ChatTurn,
    EvidenceChat,
    ExtractedPassage,
    ImportantItem,
    ImportantNote,
)
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from geo.models import PointOfInterest, VehicleTripState
from phone.models import TextMessageEvidence
from text.models import TextEvidence


class LiteralSearchTests(EvidenceViewTestMixin, TestCase):
    def message(self, text, **overrides):
        fields = {
            "case": self.case,
            "uploaded_by": self.users["owner"],
            "sender": self.person,
            "recipient": self.person,
            "title": "Message",
            "body": text,
            "occurred_at": timezone.now(),
        }
        return TextMessageEvidence.objects.create(**(fields | overrides))

    def search(self, query, **kwargs):
        return exact.search(self.case, self.users["viewer"], query, **kwargs)

    def test_default_and_independent_options_count_distinct_messages(self):
        for word in ("blue van", "VAN", "minivan", "Vanessa", "caravan"):
            self.message(word)
        for words, case, count in [
            (False, False, 5),
            (True, False, 2),
            (False, True, 3),
            (True, True, 1),
        ]:
            with self.subTest(words=words, case=case):
                result = self.search(
                    "van",
                    filters={"record_type": "text-message"},
                    whole_words=words,
                    match_case=case,
                )
                self.assertEqual((result.records, result.occurrences), (count, count))
                self.assertTrue(result.complete)
                self.assertEqual(len(result.hits), count)

    def test_unicode_offsets_punctuation_and_overlapping_starts(self):
        item = self.message("Straße 🛬 banana Li 90%_\\ café")
        for term, count, original in [
            ("STRASSE", 1, "Straße"),
            ("🛬", 1, "🛬"),
            ("ana", 2, "ana"),
            ("Li", 1, "Li"),
            ("%", 1, "%"),
            ("_", 1, "_"),
            ("\\", 1, "\\"),
            ("CAFE", 0, ""),
            ("cafÉ", 1, "café"),
        ]:
            with self.subTest(term=term):
                result = self.search(
                    term, body_only=True, filters={"record_type": "text-message"}
                )
                self.assertEqual(
                    (result.records, result.occurrences), (int(bool(count)), count)
                )
                for found, begin, text in result.hits:
                    self.assertEqual(text, original)
                    self.assertEqual(item.body[begin : begin + len(text)], original)
                    self.assertIsNotNone(
                        corpus.cite(self.case, found.locator, begin, text)
                    )

    def test_message_candidates_match_the_rendered_sender_and_recipient(self):
        self.person.first_name = " María\u00a0"
        self.person.last_name = "\tLópez "
        self.person.save()
        item = self.message("body")
        result = self.search("MARÍA LÓPEZ", filters={"record_type": "text-message"})
        self.assertEqual((result.records, result.occurrences), (1, 2))
        self.assertEqual(
            [(m.locator["pk"], word) for m, _, word in result.hits],
            [(str(item.pk), "María López")] * 2,
        )

    def test_long_and_repeated_text_pages_are_stable_and_exhaustive(self):
        term = "Boundary phrase"
        step = exact.WINDOW - len(term) - 2
        body = " " * step + term + (" / " + term) * 63
        TextEvidence.objects.create(
            case=self.case, uploaded_by=self.users["owner"], title="Test", body=body
        )
        first = self.search(term, whole_words=True)
        self.assertEqual((first.records, first.occurrences), (1, 64))
        last = self.search(term, page=3, whole_words=True, revision=first.revision)
        self.assertEqual(len(last.hits), 4)
        self.assertEqual(last.hits[-1][1], body.rindex(term))
        self.assertTrue(self.search("other", revision=first.revision).stale)
        self.message(term)
        stale = self.search(term, page=2, whole_words=True, revision=first.revision)
        self.assertTrue(stale.stale)
        self.assertFalse(stale.hits)

    @patch.object(exact, "SCAN_WINDOWS", 1)
    def test_case_preferences_do_not_hide_a_description_on_resume(self):
        self.case.description = "Runway in a retained description"
        self.case.save(update_fields=["description"])
        self.message("Runway in a message")
        result = self.search("runway", cursor="")
        self.assertTrue(result.cursor)
        self.case.reporting_timezone = "America/Toronto"
        self.case.save(update_fields=["reporting_timezone"])
        while result.cursor:
            result = self.search("runway", cursor=result.cursor)
        self.assertTrue(result.complete)
        self.assertEqual((result.records, result.occurrences), (2, 2))
        self.case.description = "Different description"
        self.case.save(update_fields=["description"])
        self.assertTrue(self.search("runway", revision=result.revision).stale)

    @patch.object(exact, "SCAN_WINDOWS", 1)
    def test_annotation_recount_limits_only_notes_and_binds_the_cursor(self):
        first = self.message("Airport")
        item = ImportantItem.objects.create(
            case=self.case, evidence_kind="text-message", evidence_id=first.pk
        )
        note = {"item": item, "body": "Airport", "author": self.users["owner"]}
        ImportantNote.objects.create(**note)
        cutoff = timezone.now()
        ImportantNote.objects.create(**note)
        self.message("Airport")
        previous = self.search("airport", cursor="", notes_through=cutoff)
        self.assertTrue(previous.cursor)
        self.assertTrue(self.search("airport", cursor=previous.cursor).stale)
        while previous.cursor:
            previous = self.search(
                "airport", cursor=previous.cursor, notes_through=cutoff
            )
        self.assertEqual(previous.records, 3)
        current = self.search("airport")
        self.assertEqual(current.records, 4)
        self.assertNotEqual(current.source_revision, previous.source_revision)

    def test_no_hits_cross_field_message_or_case_boundaries(self):
        self.message("first", title="second")
        self.message("second")
        TextEvidence.objects.create(
            case=self.other_case,
            uploaded_by=self.users["outsider"],
            title="other",
            body="firstsecond",
        )
        CaseMembership.objects.create(case=self.other_case, user=self.users["viewer"])
        self.assertEqual(self.search("firstsecond").records, 0)
        self.assertEqual(self.search("first\nTitle: second").records, 0)
        with self.assertRaises(Http404):
            exact.search(self.case, self.users["outsider"], "first")

    def test_local_search_never_touches_provider_or_original_storage(self):
        DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Airport",
            file=SimpleUploadedFile("source.txt", b"original"),
        )
        self.message("airport airport")
        with (
            patch("core.case_search.cloudflare.request", side_effect=AssertionError),
            patch(
                "core.evidence_chat.corpus.original_exists", side_effect=AssertionError
            ),
        ):
            result = self.search("airport")
            self.assertEqual(result.records, 2)
            self.assertEqual(result.occurrences, 3)
            self.assertEqual(result.missing, 1)
            self.assertFalse(result.complete)
            count = self.search(
                "airport", filters={"record_type": "text-message"}, body_only=True
            )
            self.assertEqual(
                (count.records, count.occurrences, count.missing), (1, 2, 0)
            )

    def test_important_note_is_distinct_from_its_parent(self):
        message = self.message("original")
        item = ImportantItem.objects.create(
            case=self.case,
            evidence_kind="text-message",
            evidence_id=message.pk,
            marked_by=self.users["owner"],
            marked_at=timezone.now(),
        )
        note = ImportantNote.objects.create(
            item=item, author=self.users["owner"], body="Unique word"
        )
        found, start, word = self.search("unique").hits[0]
        self.assertEqual(found.locator["surface"], "note")
        self.assertIn(f"#note-{note.pk}", found.url)
        self.login("viewer")
        listing = self.client.get(self.url("list"), {"q": "unique"})
        self.assertContains(
            listing, f"Investigator note · {note.created_at.date()}", count=1
        )
        self.assertNotContains(listing, "Investigator note · Investigator note")
        self.assertIsNotNone(corpus.cite(self.case, found.locator, start, word))
        self.assertIn(("note", ""), material.surfaces())
        TextMessageEvidence.objects.filter(pk=message.pk).update(
            is_archived=True,
            archive_changed_at=timezone.now(),
            archive_changed_by=self.users["owner"],
        )
        self.assertEqual(self.search("unique").records, 0)
        self.assertIsNone(corpus.cite(self.case, found.locator, start, word))

    def test_expired_scan_yields_after_a_small_batch_of_dense_message_bodies(self):
        for _ in range(4):
            self.message("!" * 5000)
        # The SELECT and first dense body each take longer than the budget.
        with patch.object(exact, "monotonic", side_effect=range(0, 100, 2)):
            result = self.search("!", body_only=True, cursor="")
        self.assertTrue(result.cursor)
        self.assertGreater(result.occurrences, 0)
        self.assertLessEqual(result.occurrences, 2 * exact.WINDOW)
        for _ in range(5):
            if not result.cursor:
                break
            result = self.search("!", body_only=True, cursor=result.cursor)
        self.assertTrue(result.complete)
        self.assertEqual((result.records, result.occurrences), (4, 20000))

    @patch.object(exact, "SCAN_WINDOWS", 2)
    def test_quick_matches_bound_later_windows_of_an_already_matched_record(self):
        self.message("airport " * exact.WINDOW)
        with patch.object(corpus, "material", wraps=corpus.material) as read:
            matches = list(
                exact.iter_hits(
                    self.case,
                    self.users["viewer"],
                    "airport",
                    bounded=True,
                    body_only=True,
                    filters={"record_type": "text-message"},
                )
            )
        self.assertEqual(len(matches), 1)
        self.assertLessEqual(read.call_count, 2)

    @patch.object(exact, "SCAN_WINDOWS", 1)
    def test_bounded_continuation_keeps_one_page_including_across_text_windows(self):
        self.message("airport " + ("x" * 18000) + "airport airport")
        self.message("airport airport")
        expected = self.search("airport", body_only=True)
        result = self.search("airport", body_only=True, cursor="")
        self.assertFalse(result.complete)
        self.assertNotIn("airport", result.cursor)
        for _ in range(8):
            if not result.cursor:
                break
            old = result
            result = self.search(
                "airport", body_only=True, cursor=old.cursor, revision=old.revision
            )
            self.assertFalse(result.stale)
            self.assertGreaterEqual(result.records, old.records)
            self.assertGreaterEqual(result.scanned, old.scanned)
        self.assertTrue(result.complete)
        self.assertEqual(
            (result.records, result.occurrences, result.scanned), (2, 5, 2)
        )
        self.assertEqual(result.hits, expected.hits)

    @patch.object(exact, "SCAN_WINDOWS", 1)
    def test_continuation_rejects_tampering_changes_switches_and_revocation(self):
        self.message("first")
        self.message("first first")
        result = self.search("first", body_only=True, cursor="")
        self.assertTrue(result.cursor)
        for kwargs in ({"page": 2}, {"match_case": True}, {"whole_words": True}):
            self.assertTrue(
                self.search(
                    "first", body_only=True, cursor=result.cursor, **kwargs
                ).stale
            )
        self.assertTrue(
            self.search("first", body_only=True, cursor=result.cursor + "x").stale
        )
        self.assertTrue(
            exact.search(
                self.case,
                self.users["editor"],
                "first",
                body_only=True,
                cursor=result.cursor,
            ).stale
        )
        self.assertTrue(
            exact.search(
                self.other_case,
                self.users["outsider"],
                "first",
                body_only=True,
                cursor=result.cursor,
            ).stale
        )
        self.message("later")
        self.assertTrue(
            self.search("first", body_only=True, cursor=result.cursor).stale
        )
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        with self.assertRaises(Http404):
            self.search("first", body_only=True, cursor=result.cursor)

    def document(self, title):
        return DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title=title,
            file=SimpleUploadedFile("source.txt", b"original"),
        )

    def extraction(self, *documents, status="complete"):
        inputs = snapshot_sources(
            self.case, [{"kind": "document", "id": doc.pk} for doc in documents]
        )
        run = AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.users["owner"],
            operation="native_text",
            inputs=inputs,
            status=status,
            method_version="1",
        )
        if status == "failed":
            return
        result = AnalysisResult.objects.create(
            case=self.case,
            run=run,
            data={
                "items": [
                    {
                        "label": "Text",
                        "text": "retained",
                        "source_ids": [inputs[0]["id"]],
                    }
                ]
            },
        )
        return ExtractedPassage.objects.create(
            case=self.case,
            result=result,
            kind="document",
            evidence_id=documents[0].pk,
            evidence_sha256=documents[0].sha256,
            text="retained",
        )

    def test_failed_extraction_invalidates_a_zero_hit_coverage_snapshot(self):
        document = self.document("Pending")
        inputs = snapshot_sources(self.case, [{"kind": "document", "id": document.pk}])
        run = AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.users["owner"],
            operation="native_text",
            inputs=inputs,
            status="running",
            method_version="1",
        )
        before = self.search("absent")
        self.assertEqual(
            (before.missing_extractions, before.failed_extractions), (1, 0)
        )
        AnalysisRun.objects.filter(pk=run.pk).update(progress=50)
        self.assertEqual(exact.source_revision(self.case), before.source_revision)
        AnalysisRun.objects.filter(pk=run.pk).update(status="failed")
        self.assertTrue(self.search("absent", revision=before.revision).stale)
        after = self.search("absent")
        self.assertEqual((after.missing_extractions, after.failed_extractions), (1, 1))

    def test_partial_extractions_limit_hits_and_misses_until_complete(self):
        from core.case_search.indexing import search_index_status
        from core.case_search.tests.fixtures import indexed

        document = self.document("Doc")
        partial = self.extraction(document, status="partial")
        self.extraction(document, status="partial")
        self.extraction(document, status="failed")
        filters = {"record_type": "document"}
        for query, matches in (("absent", 0), ("retained", 2)):
            with self.subTest(query=query):
                result = self.search(query, filters=filters)
                self.assertFalse(result.complete)
                self.assertEqual(result.records, matches)
                self.assertEqual(result.partial_extractions, 1)
                self.assertEqual(result.missing, 0)
                self.assertEqual(result.missing_extractions, 0)
                self.assertEqual(result.failed_extractions, 0)
        with indexed(self.case, [("passage", "", partial.pk)]):
            status = search_index_status(self.case)
            self.assertEqual(status["partial_extractions"], 1)
            self.assertEqual(status["missing_extractions"], 0)
        cutoff = timezone.now()
        self.extraction(document)
        self.assertTrue(self.search("absent", filters=filters).complete)
        result = self.search("retained", filters=filters)
        self.assertTrue(result.complete)
        self.assertEqual((result.partial_extractions, result.records), (0, 3))
        frozen = self.search("absent", filters=filters, through=cutoff)
        self.assertFalse(frozen.complete)
        self.assertEqual(frozen.partial_extractions, 1)

    @patch.object(exact, "SCAN_WINDOWS", 1)
    def test_resumed_coverage_separates_partial_missing_and_failed_files(self):
        self.extraction(self.document("First"), status="partial")
        self.extraction(self.document("Second"), status="failed")
        self.document("Third")
        filters = {"record_type": "document"}
        result = self.search("absent", filters=filters, cursor="")
        self.assertTrue(result.cursor)
        for _ in range(4):
            if not result.cursor:
                break
            result = self.search("absent", filters=filters, cursor=result.cursor)
        self.assertFalse(result.cursor)
        self.assertFalse(result.complete)
        self.assertEqual(result.partial_extractions, 1)
        self.assertEqual((result.missing, result.missing_extractions), (2, 2))
        self.assertEqual(result.failed_extractions, 1)

    def test_coverage_excludes_archived_inputs_and_separates_failed_extraction(self):
        first, second, third = [self.document(s) for s in ["Alpha", "Beta", "Third"]]
        self.extraction(first, second)
        self.extraction(third, status="failed")
        result = self.search("retained")
        self.assertEqual(
            (result.records, result.missing_extractions, result.failed_extractions),
            (1, 2, 1),
        )
        DocumentEvidence.objects.filter(pk=second.pk).update(
            is_archived=True,
            archive_changed_at=timezone.now(),
            archive_changed_by=self.users["owner"],
        )
        result = self.search("retained")
        self.assertFalse(result.complete)
        self.assertEqual(
            (result.records, result.missing_extractions, result.failed_extractions),
            (0, 2, 1),
        )

    def test_note_search_never_checks_remote_storage_for_a_finding_or_chat_parent(self):
        original = self.document("Original")
        passage = self.extraction(original)
        owner = self.users["owner"]
        chat = EvidenceChat.objects.create(
            case=self.case, created_by=owner, title="Thread"
        )
        turn = ChatTurn.objects.create(
            case=self.case,
            chat=chat,
            asked_by=owner,
            ordinal=1,
            submission_id=uuid4(),
            question="Source",
            status="complete",
        )
        found = self.search("Original", filters={"record_type": "document"}).hits[0][0]
        source_row(turn, found.locator, "context").save()
        for fields in (
            dict(finding_result=passage.result, item_index=0),
            dict(chat_turn=turn),
        ):
            item = ImportantItem.objects.create(case=self.case, **fields)
            ImportantNote.objects.create(item=item, author=owner, body="Check further")
        with (
            patch(
                "core.evidence_chat.corpus.original_exists", side_effect=AssertionError
            ),
            patch(
                "core.analysis.source_resolution.original_exists",
                side_effect=AssertionError,
            ),
        ):
            result = self.search("Check further")
        self.assertEqual(result.records, 2)
        self.assertEqual({hit[0].locator["surface"] for hit in result.hits}, {"note"})

    def test_annotations_and_trip_changes_invalidate_a_page_but_a_mark_does_not(self):
        message = self.message("original")
        query = "original"
        before = self.search(query)
        important = ImportantItem.objects.create(
            case=self.case,
            evidence_kind="text-message",
            evidence_id=message.pk,
            marked_by=self.users["owner"],
            marked_at=timezone.now(),
        )
        self.assertEqual(exact.source_revision(self.case), before.source_revision)
        ImportantNote.objects.create(
            item=important, author=self.users["owner"], body="original"
        )
        self.assertTrue(self.search(query, revision=before.revision).stale)
        before = self.search(query)
        PointOfInterest.objects.create(
            person=self.person,
            created_by=self.users["owner"],
            latitude="44",
            longitude="-80",
            address="Original",
        )
        self.assertTrue(self.search(query, revision=before.revision).stale)
        before = self.search(query)
        VehicleTripState.objects.update_or_create(
            case=self.case, vehicle=self.vehicle, defaults={"revision": 16}
        )
        self.assertTrue(self.search(query, revision=before.revision).stale)
