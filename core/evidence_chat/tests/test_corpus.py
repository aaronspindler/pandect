"""Chat windows resolve current same-case versions and quote the exact material."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

from allauth.account.models import EmailAddress
from django.db.models import Value
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from core.analysis.catalogue import project_result
from core.analysis.source_selection import snapshot_sources
from core.case_search import material
from core.case_search.cloudflare import HostedSearchError
from core.evidence_chat import corpus
from core.evidence_chat.corpus import cite, discover, read_window
from core.models import AnalysisResult, AnalysisRun, ExtractedPassage
from core.tests.testing import EvidenceTestMixin
from document.models import DocumentEvidence
from geo.models import LocationEvidence
from image.models import ImageEvidence
from phone.models import (
    CallEvidenceAttachment,
    PhoneCallEvidence,
    ScreenshotMessageContext,
    ScreenshotMessageSource,
    TextMessageEvidence,
)


class CorpusTests(EvidenceTestMixin, TestCase):
    def test_review_uses_an_eligible_screenshot_and_checks_its_time_source(self):
        clock = self.create_evidence()
        message = self.create_evidence(TextMessageEvidence, occurred_at=timezone.now())
        ScreenshotMessageContext.objects.create(
            case=self.case,
            message=message,
            import_id=uuid4(),
            position=0,
            app="messenger",
            method_version="1",
            time_source_kind="text",
            time_source_id=clock.pk,
            time_source_sha256=clock.sha256,
            time_set_by=self.owner,
            time_set_at=timezone.now(),
        )
        first, second = (
            self.create_evidence(ImageEvidence),
            self.create_evidence(ImageEvidence),
        )
        for index, image in enumerate((first, second)):
            ScreenshotMessageSource.objects.create(
                case=self.case,
                message=message,
                image=image,
                source_sha256=image.sha256,
                position=index,
                region=[0.125, 0.25, 0.625, 0.75],
                side="right",
            )
        cutoff = timezone.now()
        changed_after_cutoff = cutoff + timedelta(microseconds=1)
        first.archive_changed_at = changed_after_cutoff
        first.archive_changed_by = self.owner
        first.save()
        (locator,) = discover(
            self.case, False, through=cutoff, original_kinds=["text-message"]
        )
        self.assertIn(corpus.dependency("image", second.pk), locator["dependencies"])
        self.assertNotIn(corpus.dependency("image", first.pk), locator["dependencies"])
        clock.archive_changed_at = changed_after_cutoff
        clock.archive_changed_by = self.owner
        clock.save()
        self.assertIsNone(read_window(self.case, locator, through=cutoff))

    def test_delayed_review_and_resume_check_restoration_of_call_parent(self):
        call = self.create_evidence(PhoneCallEvidence)
        CallEvidenceAttachment.objects.create(
            case=self.case,
            phone_call=call,
            uploaded_by=self.editor,
            transcript="Synthetic transcript",
        )
        cutoff = timezone.now()
        frozen = list(discover(self.case, False, through=cutoff, review=True))
        self.assertEqual({loc["surface"] for loc in frozen}, {"original", "attachment"})
        for archived in (True, False):
            call.is_archived = archived
            call.archive_changed_at = timezone.now()
            call.archive_changed_by = self.owner
            call.save()
        self.assertEqual(list(discover(self.case, False, through=cutoff)), [])
        self.assertEqual(len(list(discover(self.case, True, through=cutoff))), 2)
        for loc in frozen:
            self.assertIsNone(read_window(self.case, loc, through=cutoff))
            self.assertIsNotNone(
                read_window(self.case, loc, through=call.archive_changed_at)
            )

    def test_review_body_stamp_is_reused_only_in_the_same_evidence_revision(self):
        message = self.create_evidence(TextMessageEvidence, body="Mica left the port.")
        (locator,) = discover(self.case, False, review=True)
        legacy = {
            key: value for key, value in locator.items() if key != "verified_body"
        }
        self.assertEqual(
            read_window(self.case, legacy, 0, 4, review=True)["text"], "Mica"
        )

        # Another case's write leaves the stored version reusable. Forcing an
        # invalid fallback digest proves whether PostgreSQL chose that branch.
        self.create_evidence(case=self.other_case)
        with patch.object(corpus, "text_sha256", return_value=Value("invalid")):
            self.assertEqual(
                read_window(self.case, locator, 0, 4, review=True)["text"], "Mica"
            )
            self.assertIsNone(read_window(self.case, locator, 0, 4))
            self.assertIsNone(read_window(self.case, legacy, 0, 4, review=True))
            self.create_evidence()
            self.assertIsNone(read_window(self.case, locator, 0, 4, review=True))

        current = read_window(self.case, locator, 0, 4, review=True)
        self.assertEqual(current["text"], "Mica")
        self.assertGreater(
            current["verified_body"]["revision"], locator["verified_body"]["revision"]
        )
        locator["verified_body"] = current["verified_body"]
        with patch.object(corpus, "text_sha256", return_value=Value("invalid")):
            self.assertEqual(
                read_window(self.case, locator, 0, 4, review=True)["text"], "Mica"
            )

        # A direct same-length edit outside the requested excerpt also
        # advances the evidence revision and invalidates the frozen locator.
        TextMessageEvidence.objects.filter(pk=message.pk).update(
            body="Mica left the pond."
        )
        self.assertIsNone(read_window(self.case, locator, 0, 4, review=True))

    def test_late_match_notes_and_scope(self):
        target = "Café Quayside"
        long_body = "earlier entries\n" * 500 + target
        message = self.create_evidence(TextMessageEvidence, body=long_body)
        self.create_evidence(description="only-seen-in-annotations")
        self.create_evidence(case=self.other_case, body=target)
        loc = next(
            loc
            for loc in discover(self.case, False)
            if loc["evidence_id"] == str(message.pk)
        )
        position = long_body.index(target)
        ref = cite(self.case, loc, position, target)
        self.assertIn("#message-", ref["url"])
        self.assertIsNone(cite(self.case, loc, position - 1, target))
        self.assertIsNone(read_window(self.other_case, loc))
        self.assertNotIn(
            "only-seen-in-annotations", str(list(discover(self.case, False)))
        )

        message.is_archived = True
        message.archive_changed_by = self.owner

        message.archive_changed_at = timezone.now()
        message.save()
        self.assertIsNone(read_window(self.case, loc))
        self.assertEqual(
            cite(self.case, loc, position, target, include_archived=True)["quote"],
            target,
        )

    def test_cited_text_range_opens_exact_repeated_wording_with_escaping(self):
        item = self.create_evidence(
            id=UUID("caf00000-0000-4000-8000-000000000001"), body="café <em> café <em>"
        )
        before_addition = timezone.now()
        self.create_evidence(body="New material")
        (loc,) = discover(self.case, False, through=before_addition)
        quote = "café <em>"
        ref = cite(self.case, loc, item.body.rindex(quote), quote)
        self.assertEqual(
            ref["url"],
            reverse(
                "core:evidence:detail",
                args=(self.case.pk, "text", item.pk),
                query={"passage": "10-19"},
                fragment="cited-passage",
            ),
        )
        self.client.force_login(self.owner)
        EmailAddress.objects.create(
            user=self.owner, email="owner@example.test", verified=True
        )
        response = self.client.get(ref["url"])
        self.assertContains(
            response,
            'café &lt;em&gt; <mark id="cited-passage" tabindex="-1">'
            "café &lt;em&gt;</mark>",
        )
        url = ref["url"].split("?")[0]
        self.assertNotContains(
            self.client.get(url, {"passage": "1-999999999999999999"}),
            'id="cited-passage"',
        )
        self.assertNotContains(
            self.client.get(url, {"passage": "4-2"}), 'id="cited-passage"'
        )

    def test_structured_original_and_media_gap(self):
        location = self.create_evidence(LocationEvidence, address="North harbour")
        file = self.create_evidence(DocumentEvidence)
        sources = {loc["pk"]: loc for loc in discover(self.case, False)}
        loc = sources[str(location.pk)]
        window = read_window(self.case, loc)
        quote = "Address: North harbour"
        self.assertEqual(
            cite(self.case, loc, window["text"].index(quote), quote)["url"],
            window["url"],
        )
        self.assertIn("no retained extraction", sources[str(file.pk)]["gap"])
        with file.file.storage.open(file.file.name):
            self.assertIn(
                file.original_filename,
                read_window(self.case, sources[str(file.pk)])["text"],
            )
        file.file.storage.delete(file.file.name)
        self.assertIsNone(read_window(self.case, sources[str(file.pk)]))

    def test_file_coverage_requires_a_passage_within_the_review_scope(self):
        first = self.create_evidence(DocumentEvidence, title="First log")
        second = self.create_evidence(DocumentEvidence, title="Second log")
        before_extraction = timezone.now()
        inputs = snapshot_sources(
            self.case, [{"kind": "document", "id": doc.pk} for doc in (first, second)]
        )
        run = AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.owner,
            operation="native_text",
            inputs=inputs,
            status="complete",
            method_version="1",
        )
        result = AnalysisResult.objects.create(case=self.case, run=run)
        passage = ExtractedPassage.objects.create(
            case=self.case,
            result=result,
            kind="document",
            evidence_id=first.pk,
            evidence_sha256=first.sha256,
            text="First log entry.",
        )
        second.is_archived = True
        second.archive_changed_by = self.owner
        second.archive_changed_at = timezone.now()
        second.save()

        (active,) = discover(self.case, False)
        self.assertEqual(active["pk"], str(first.pk))
        self.assertIn("no retained extraction", active["gap"])
        included = {loc["pk"]: loc for loc in discover(self.case, True)}
        self.assertFalse(included[str(first.pk)]["gap"])
        self.assertIn(str(passage.pk), included)
        earlier = {
            loc["pk"]: loc
            for loc in discover(self.case, True, through=before_extraction)
        }
        self.assertIn("no retained extraction", earlier[str(first.pk)]["gap"])
        self.assertNotIn(str(passage.pk), earlier)

        cutoff = timezone.now()
        second.is_archived = False
        second.archive_changed_at = cutoff + timedelta(microseconds=1)
        second.save()
        (active,) = discover(self.case, False, through=cutoff)
        self.assertEqual(active["pk"], str(first.pk))
        self.assertIn("no retained extraction", active["gap"])
        locator = included[str(passage.pk)]
        self.assertIsNone(read_window(self.case, locator, through=cutoff))
        self.assertIsNotNone(
            read_window(self.case, locator, through=cutoff, include_archived=True)
        )

    def test_partial_page_and_finding_refs_require_intact_original(self):
        document = self.create_evidence(DocumentEvidence)
        inputs = snapshot_sources(self.case, [{"kind": "document", "id": document.pk}])
        run = AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.owner,
            operation="native_text",
            inputs=inputs,
            status="partial",
            method_version="1",
        )
        text = "The pickup moved to Friday."
        entry = {
            "label": "Page 9",
            "text": text,
            "source_ids": [inputs[0]["id"]],
            "anchors": [{"source_id": inputs[0]["id"], "page": 9}],
            "values": {},
        }
        result = AnalysisResult.objects.create(
            case=self.case, run=run, data={"items": [entry]}
        )
        project_result(result)
        passage = ExtractedPassage.objects.create(
            case=self.case,
            result=result,
            evidence_id=document.pk,
            evidence_sha256=document.sha256,
            kind="document",
            item_index=0,
            text=text,
            anchors=entry["anchors"],
        )
        values = list(discover(self.case, False))
        self.assertEqual([loc["surface"] for loc in values], ["original", "passage"])
        loc = values[-1]
        self.assertEqual(loc["pk"], str(passage.pk))
        self.assertIn("partial", loc["gap"])
        self.assertIn("Page 9", loc["label"])
        self.assertEqual(
            loc["dependencies"], [{"kind": "document", "id": str(document.pk)}]
        )
        self.assertIn(
            "#finding-1", cite(self.case, loc, text.index("Friday"), "Friday")["url"]
        )
        interpretation = AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.owner,
            operation="entities",
            inputs=inputs,
            status="complete",
            method_version="1",
        )
        report = AnalysisResult.objects.create(
            case=self.case,
            run=interpretation,
            data={"items": [dict(entry, label="Retained identifier")]},
        )
        project_result(report)
        finding = next(
            s for s in discover(self.case, False) if s["surface"] == "finding"
        )
        self.assertIn("Derived finding", finding["label"])
        self.assertEqual(finding["record_key"], loc["record_key"])

        with patch.object(document.file.storage, "exists", side_effect=OSError):
            for locator in (loc, finding):
                source = SimpleNamespace(
                    surface=locator["surface"], kind="", source_key=locator["pk"]
                )
                with self.assertRaisesMessage(
                    HostedSearchError, "search_storage_unavailable"
                ):
                    material.read(self.case, source)
                self.assertIsNone(read_window(self.case, locator))

        document.file.storage.delete(document.file.name)
        self.assertIsNone(read_window(self.case, loc))
        self.assertIsNone(read_window(self.case, finding))
