from email.message import EmailMessage
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase

from core.analysis.errors import AnalysisError
from core.analysis.services import start_run
from core.analysis.worker import process_run
from core.models import AnalysisRun
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from people.models import Person
from phone.models import TextMessageEvidence
from text.analysis.full_writing_search import start_full_writing_search
from text.analysis.ranked_pair import (
    analyze_ranked_pair,
    freeze_ranked_pair,
    ranked_pair_sources,
)
from text.analysis.written_communication import assign_writing, attribution_revision
from text.models import TextEvidence
from text.tests.test_writing_match import message


class RankedPairTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.peer = Person.objects.create(case=self.case, first_name="Peer")
        self.author = Person.objects.create(case=self.case, first_name="Reference")

    def original(self, writer, body):
        return TextMessageEvidence.objects.create(
            case=self.case,
            sender=writer,
            recipient=self.peer,
            uploaded_by=self.users["owner"],
            title="Original message",
            body=body,
        )

    def rank(self, **kwargs):
        ranking, _ = start_full_writing_search(
            self.users["owner"], self.case.pk, **kwargs
        )
        process_run(ranking.pk)
        ranking.refresh_from_db()
        self.assertEqual(ranking.status, "complete", ranking.error_code)
        return ranking, {
            "ranking_run_id": str(ranking.pk),
            "candidate_id": str(self.author.pk),
        }

    def test_pasted_source_and_origin_keep_separate_roles(self):
        origin = self.original(self.person, message(2))
        reference = self.original(self.author, message(3))
        paste = f"  {message(4)}\n> quoted reply!\n"
        _, link = self.rank(pasted_text=paste, origin_message_id=origin.pk)
        scope, inputs = freeze_ranked_pair(self.case, link, [], None, None)
        self.assertEqual(scope["pasted_text"], paste)
        self.assertEqual(scope["sample_count"], 0)
        self.assertEqual(scope["ranking_position"], 1)
        self.assertEqual(
            scope["coverage"]["left"],
            dict.fromkeys(("selected", "eligible", "contributing", "total"), 1),
        )
        self.assertEqual(
            [row["writing_role"] for row in inputs], ["origin", "reference"]
        )
        self.assertEqual(
            [row["evidence_id"] for row in inputs], [str(origin.pk), str(reference.pk)]
        )
        result = analyze_ranked_pair(self.case, scope, inputs, lambda n: None)[
            "pair_comparison"
        ]
        self.assertIsNone(result["probability"])
        docs = result["left"]["documents"]
        self.assertEqual([doc["id"] for doc in docs], ["paste"])
        self.assertIn(
            "quoted reply",
            paste[docs[0]["exclusions"][0]["start"] : docs[0]["exclusions"][0]["end"]],
        )
        self.assertEqual(
            [d["id"] for d in result["right"]["documents"]], [inputs[1]["id"]]
        )
        passages = ranked_pair_sources(self.case, scope, inputs)
        self.assertEqual(set(passages), {"paste", inputs[1]["id"]})
        self.assertEqual(passages["paste"]["text"], paste)
        self.assertEqual(
            passages[inputs[1]["id"]]["url"],
            self.url("detail", reference, "text-message"),
        )

    def test_receipt_retry_and_untrusted_selections(self):
        reference = self.original(self.author, message(3))
        paste = message(4)
        origin = self.original(self.person, message(2))
        ranking, link = self.rank(pasted_text=paste, origin_message_id=origin.pk)
        scope, inputs = freeze_ranked_pair(self.case, link, [], None, None)
        previous = AnalysisRun.objects.create(
            case=self.case,
            requested_by=self.users["owner"],
            operation="pair_authorship",
            parameters={"writing_scope": scope},
            inputs=inputs,
        )
        choices = [{"kind": row["kind"], "id": row["evidence_id"]} for row in inputs]
        self.assertEqual(
            freeze_ranked_pair(self.case, link, [], None, previous), (scope, inputs)
        )
        self.assertEqual(
            freeze_ranked_pair(self.case, previous.parameters, choices, previous, None),
            (scope, inputs),
        )
        with self.assertRaises(ValidationError):
            freeze_ranked_pair(
                self.case, previous.parameters, choices[::-1], previous, None
            )
        with self.assertRaises(AnalysisError):
            freeze_ranked_pair(
                self.case,
                {"writing_scope": scope | {"pasted_text": "replacement"}},
                choices,
                previous,
                None,
            )
        for forged in (
            link | {"ids": []},
            link | {"pasted_text": paste},
            {"writing_scope": scope},
        ):
            with self.subTest(forged=forged.keys()), self.assertRaises(ValidationError):
                freeze_ranked_pair(self.case, forged, [], None, None)
        with self.assertRaises(ValidationError):
            freeze_ranked_pair(self.case, link, [str(reference.pk)], None, None)
        with self.assertRaises(ValidationError):
            freeze_ranked_pair(self.other_case, link, [], None, None)
        with self.assertRaises(ValidationError):
            freeze_ranked_pair(
                self.case, link | {"candidate_id": str(uuid4())}, [], None, None
            )
        AnalysisRun.objects.filter(pk=ranking.pk).update(status="failed")
        with self.assertRaises(ValidationError):
            freeze_ranked_pair(self.case, link, [], None, None)

    def test_mixed_attributed_slices_resolve_to_exact_original_locations(self):
        intro = "Another writer's introduction.\n"
        body = message(1)
        letter = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Joint letter",
            body=intro + body,
        )
        selection = dict(
            kind="text",
            source_id=letter.pk,
            start=len(intro),
            end=len(letter.body),
            confirmed=True,
        )
        assigned = assign_writing(
            self.users["owner"], self.case.pk, person_id=self.person.pk, **selection
        )
        self.author.email = "sender@example.test"
        self.author.save()
        mail = EmailMessage()
        mail["From"] = self.author.email
        mail["To"] = "recipient@example.test"
        mail.set_content(message(2))
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Reference email",
            file=SimpleUploadedFile("reference.eml", mail.as_bytes()),
        )
        extraction, _ = start_run(
            self.users["owner"],
            self.case.pk,
            "native_text",
            [{"kind": "document", "id": str(document.pk)}],
        )
        process_run(extraction.pk)
        _, link = self.rank(contact_id=self.person.pk, passage_ids=[assigned.pk])
        scope, inputs = freeze_ranked_pair(self.case, link, [], None, None)
        left, right = inputs
        self.assertEqual(scope["sample_count"], 1)
        views = ranked_pair_sources(self.case, scope, inputs)
        self.assertEqual(
            views[left["id"]],
            {
                "text": body,
                "title": letter.title,
                "url": self.url("detail", letter),
                "offset": len(intro),
                "highlight": True,
            },
        )
        extracted = views[right["id"]]
        self.assertEqual(extracted["text"].strip(), message(2))
        self.assertFalse(extracted["highlight"])
        self.assertIn(str(extraction.pk), extracted["url"])
        result = analyze_ranked_pair(self.case, scope, inputs, lambda n: None)[
            "pair_comparison"
        ]
        self.assertEqual(result["left"]["documents"][0]["original_length"], len(body))
        self.assertEqual(
            result["right"]["documents"][0]["original_length"], len(extracted["text"])
        )
        assign_writing(
            self.users["owner"],
            self.case.pk,
            person_id=self.peer.pk,
            replace_revision=attribution_revision(assigned),
            **selection,
        )
        with self.assertRaises(AnalysisError):
            freeze_ranked_pair(self.case, link, [], None, None)
