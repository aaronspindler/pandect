from email.message import EmailMessage
from hashlib import sha256

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import Http404
from django.test import TestCase

from cases.models import CaseActivity
from core.analysis.errors import AnalysisError
from core.analysis.services import start_run
from core.analysis.worker import process_run
from core.evidence.retention import set_evidence_archive
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from people.models import Person
from text.analysis.written_communication import (
    assign_writing,
    attribution_revision,
    get_writing_source,
    iter_written_reference_snapshots,
    reopen_written_reference,
)
from text.models import TextEvidence


class WrittenCommunicationTests(EvidenceViewTestMixin, TestCase):
    def original(self, body):
        return TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Retained letter",
            body=body,
        )

    def assignment(self, source, start, end, **overrides):
        return assign_writing(
            overrides.pop("actor", self.users["editor"]),
            self.case.pk,
            **{
                "kind": source.kind,
                "source_id": source.id,
                "person_id": self.person.pk,
                "start": start,
                "end": end,
                "source_version": source.version,
                **overrides,
            },
        )

    def email(self, message, filename="retained.eml"):
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Retained mail",
            file=SimpleUploadedFile(filename, message.as_bytes()),
        )
        run, _ = start_run(
            self.users["owner"],
            self.case.pk,
            "native_text",
            [{"kind": "document", "id": str(document.pk)}],
        )
        process_run(run.pk)
        run.refresh_from_db()
        self.assertIn(run.status, ("complete", "partial"), run.error_code)
        return document, run.result.passages.get()

    def test_retains_distinct_authors_and_exact_unicode_passages(self):
        first = "  Café at noon 🌿.\r\n"
        second = "Meet me by the stairwell.  "
        original = self.original(first + second)
        source = get_writing_source(self.case, "text", original.pk)
        other = Person.objects.create(case=self.case, first_name="Second writer")
        before = CaseActivity.objects.get(case=self.case).evidence
        one = self.assignment(source, 0, len(first))
        self.assignment(
            source,
            len(first),
            len(source.text),
            person_id=other.pk,
            confirmed=True,
        )
        self.assertGreater(CaseActivity.objects.get(case=self.case).evidence, before)

        snapshots = list(iter_written_reference_snapshots(self.case))
        self.assertEqual(len(snapshots), 2)
        by_person = {
            str(reference.person_id): (reference.text, reference.attribution)
            for snapshot in snapshots
            if (reference := reopen_written_reference(self.case, snapshot))
        }
        self.assertEqual(
            by_person,
            {
                str(self.person.pk): (first, "recorded"),
                str(other.pk): (second, "confirmed"),
            },
        )
        (frozen,) = iter_written_reference_snapshots(
            self.case, attribution_ids=[one.pk]
        )
        self.assertEqual(frozen["sha256"], original.sha256)
        self.assertEqual(
            frozen["written"]["text_sha256"], sha256(first.encode()).hexdigest()
        )
        workflow = {
            "writer": str(self.person.pk),
            "context": list(source.context),
            "writing_type": "text",
            "attribution": "recorded",
            "writing_role": "reference",
        }
        self.assertEqual(
            reopen_written_reference(self.case, frozen | workflow).text, first
        )
        with self.assertRaises(AnalysisError):
            reopen_written_reference(
                self.case, frozen | workflow | {"writer": str(other.pk)}
            )
        self.assertFalse(
            list(iter_written_reference_snapshots(self.case, excluded=[source.context]))
        )
        questioned = reopen_written_reference(self.case, source.snapshot(len(first)))
        self.assertEqual(questioned.text, second)
        self.assertIsNone(questioned.person_id)

    def test_rejects_access_conflicts_and_stale_attribution(self):
        original = self.original(
            "A recorded first passage. A different second passage."
        )
        source = get_writing_source(self.case, "text", original.pk)
        another_case_person = Person.objects.create(
            case=self.other_case, first_name="Unrelated writer"
        )
        with self.assertRaises(PermissionDenied):
            self.assignment(source, 0, 20, actor=self.users["viewer"])
        with self.assertRaises(Http404):
            self.assignment(source, 0, 20, actor=self.users["outsider"])
        with self.assertRaises(ValidationError):
            self.assignment(source, 0, 20, person_id=another_case_person.pk)
        assignment = self.assignment(source, 0, 20)
        with self.assertRaises(ValidationError):
            self.assignment(source, 10, 30)
        (saved,) = iter_written_reference_snapshots(self.case)
        self.assignment(
            source,
            0,
            20,
            confirmed=True,
            replace_revision=attribution_revision(assignment),
        )
        with self.assertRaises(AnalysisError):
            reopen_written_reference(self.case, saved)
        self.assertEqual(
            reopen_written_reference(self.case, saved, saved=True).attribution,
            "recorded",
        )
        with self.assertRaises(AnalysisError):
            reopen_written_reference(self.other_case, saved, saved=True)
        set_evidence_archive(
            self.users["owner"], self.case.pk, "text", original.pk, archived=True
        )
        self.assertEqual(list(iter_written_reference_snapshots(self.case)), [])
        with self.assertRaises(AnalysisError):
            reopen_written_reference(self.case, saved, saved=True)
        with self.assertRaises(Http404):
            get_writing_source(self.case, "text", original.pk)

    def test_email_matches_unique_recorded_sender_and_ignores_history(self):
        self.person.email = "sender@example.test"
        self.person.save(update_fields=["email"])
        message = EmailMessage()
        message["From"] = "Original sender <sender@example.test>"
        message["To"] = "reader@example.test"
        message["Subject"] = "Header excluded from style"
        message.set_content(
            "I will wait by the west gate.\n\n"
            "On Monday, Another Writer wrote:\nEarlier writing by another person.\n"
        )
        original, extraction = self.email(message)
        (snapshot,) = iter_written_reference_snapshots(self.case)
        reference = reopen_written_reference(self.case, snapshot)
        self.assertEqual(reference.person_id, self.person.pk)
        self.assertEqual(reference.attribution, "recorded")
        self.assertEqual(reference.source.source_type, "email")
        self.assertEqual(reference.source.context, ("document", str(original.pk)))
        self.assertEqual(reference.text.strip(), "I will wait by the west gate.")
        self.assertNotIn("Earlier writing", reference.text)
        self.assertEqual(snapshot["result_id"], str(extraction.result_id))
        self.assertEqual(snapshot["written"]["anchors"], extraction.anchors)
        self.assertEqual(
            list(
                iter_written_reference_snapshots(
                    self.case, attribution_ids=[reference.attribution_id]
                )
            ),
            [snapshot],
        )

        Person.objects.create(
            case=self.case, first_name="Duplicate address", email=self.person.email
        )
        self.assertEqual(list(iter_written_reference_snapshots(self.case)), [])
        with self.assertRaises(AnalysisError):
            reopen_written_reference(self.case, snapshot)
        source = get_writing_source(self.case, "passage", extraction.pk)
        own_words = reference.text
        self.assignment(source, 0, len(own_words), confirmed=True)
        (verified,) = iter_written_reference_snapshots(self.case)
        assigned = reopen_written_reference(self.case, verified)
        self.assertEqual(
            (assigned.text, assigned.attribution), (own_words, "confirmed")
        )
        original.file.delete(save=False)
        with self.assertRaises(AnalysisError):
            reopen_written_reference(self.case, verified, saved=True)

    def test_html_email_uses_explicit_attribution_for_readable_text(self):
        self.person.email = "sender@example.test"
        self.person.save(update_fields=["email"])
        message = EmailMessage()
        message["From"] = self.person.email
        message.set_content(
            "<p>My own words.</p><blockquote>Copied words.</blockquote>", subtype="html"
        )
        _, extraction = self.email(message)
        self.assertEqual(list(iter_written_reference_snapshots(self.case)), [])
        source = get_writing_source(self.case, "passage", extraction.pk)
        self.assertIn("Copied words.", source.text)
        self.assignment(source, 0, len("My own words."), confirmed=True)
        (snapshot,) = iter_written_reference_snapshots(self.case)
        self.assertEqual(
            reopen_written_reference(self.case, snapshot).text, "My own words."
        )
