from email.message import EmailMessage
from uuid import uuid4

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from core.analysis.services import start_run
from core.analysis.worker import process_run
from core.models import AnalysisRun
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from people.models import Person
from phone.models import TextMessageEvidence
from text.analysis.written_communication import assign_writing, get_writing_source
from text.models import TextEvidence, WrittenAttribution


class FullWritingViewTests(EvidenceViewTestMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.other_writer = Person.objects.create(
            case=cls.case, first_name="Other writer"
        )
        cls.message = TextMessageEvidence.objects.create(
            case=cls.case,
            uploaded_by=cls.users["owner"],
            title="Sender's original message",
            sender=cls.person,
            recipient=cls.other_writer,
            body="Please let me know whether our packet is ready to send.",
        )
        cls.letter = TextEvidence.objects.create(
            case=cls.case,
            uploaded_by=cls.users["owner"],
            title="Letter with a reply",
            body="First writer’s original letter.\r\nSecond writer’s reply.",
        )
        cls.foreign = TextEvidence.objects.create(
            case=cls.other_case,
            uploaded_by=cls.users["outsider"],
            title="Another case's source",
            body="Private source only in the other case.",
        )

    def setUp(self):
        super().setUp()
        self.login("editor")
        self.search = reverse("people:case_writing_search", args=[self.case.pk])
        self.payload = {
            "kind": "message",
            "action": "analyze",
            "submission_id": uuid4(),
        }

    def _attribution_url(self, source):
        return reverse(
            "people:written_attribution", args=[self.case.pk, "text", source.pk]
        )

    def _attribute(self, source, person, *, start=0, end=None, confirmed=False):
        return assign_writing(
            self.users["editor"],
            self.case.pk,
            kind="text",
            source_id=source.pk,
            person_id=person.pk,
            start=start,
            end=len(source.body) if end is None else end,
            confirmed=confirmed,
        )

    def test_people_entry_queues_an_exact_paste_and_restores_it_for_a_new_search(self):
        people = self.client.get(reverse("people:list", args=[self.case.pk]))
        self.assertContains(people, self.search)
        self.assertContains(
            self.client.get(self.search),
            "Authorized case members can reopen this exact text from the saved report.",
        )
        sample = "  Exact pasted words.\r\nAnother paragraph.  "
        response = self.client.post(self.search, self.payload | {"sample": sample})
        run = AnalysisRun.objects.get(submission_id=self.payload["submission_id"])
        self.assertEqual(run.operation, "full_writing_search")
        self.assertEqual(run.parameters["writing_scope"]["pasted_text"], sample)
        self.assertRedirects(
            response,
            reverse("core:analysis:detail", args=[self.case.pk, run.pk]),
            fetch_redirect_response=False,
        )
        review = self.client.get(self.search, {"from_run": run.pk})
        self.assertEqual(review.context["form"]["sample"].value(), sample)

    def test_selected_messages_and_passages_can_come_from_the_same_writer(self):
        attribution = self._attribute(self.letter, self.person)
        selected_message = f"message:{self.message.pk}"
        browse = self.client.post(
            self.search,
            self.payload
            | {"action": "browse", "kind": "passage", "sources": selected_message},
        )
        self.assertEqual(browse.context["retained"], selected_message)
        self.assertContains(browse, "First writer’s original letter.")
        response = self.client.post(
            self.search,
            self.payload
            | {
                "kind": "passage",
                "retained": selected_message,
                "sources": f"passage:{attribution.pk}",
            },
        )
        self.assertEqual(response.status_code, 302)
        run = AnalysisRun.objects.get(submission_id=self.payload["submission_id"])
        self.assertEqual(run.parameters["writing_scope"]["sample_count"], 2)
        self.assertEqual(
            run.parameters["writing_scope"]["passage_ids"], [str(attribution.pk)]
        )
        self.assertEqual(run.inputs[0]["evidence_id"], str(self.message.pk))
        saved = self.client.get(self.search, {"from_run": run.pk})
        self.assertEqual(
            saved.context["selected_keys"],
            {selected_message, f"passage:{attribution.pk}"},
        )

    def test_paste_accepts_a_known_source_but_rejects_foreign_sources(self):
        origin = f"source-text:{self.letter.pk}"
        response = self.client.get(self.search, {"origin": origin})
        self.assertContains(response, "Letter with a reply")
        response = self.client.post(
            self.search, self.payload | {"sample": "Sample text", "origin": origin}
        )
        self.assertEqual(response.status_code, 302)
        run = AnalysisRun.objects.get(submission_id=self.payload["submission_id"])
        self.assertEqual(
            run.parameters["writing_scope"]["origin_source"],
            ["text", str(self.letter.pk)],
        )
        response = self.client.post(
            self.search,
            self.payload
            | {
                "submission_id": uuid4(),
                "sample": "Sample text",
                "origin": f"source-text:{self.foreign.pk}",
            },
        )
        self.assertContains(
            response, "Choose an available source from this case.", status_code=400
        )
        self.assertNotContains(response, self.foreign.body, status_code=400)

    def test_attribution_can_record_separate_writers_and_preserves_original(self):
        source = get_writing_source(self.case, "text", self.letter.pk)
        url = self._attribution_url(self.letter)
        self.assertContains(self.client.get(url), "Compare a paste from this source")
        excerpts = (
            (self.person, "First writer’s original letter.\r\n", True),
            (self.other_writer, "Second writer’s reply.", False),
        )
        for person, excerpt, confirmed in excerpts:
            response = self.client.post(
                url,
                {
                    "person": person.pk,
                    "scope": "passage",
                    "excerpt": excerpt,
                    "source_version": source.version,
                    "confirmed": "on" if confirmed else "",
                },
            )
            self.assertRedirects(response, url, fetch_redirect_response=False)
        rows = WrittenAttribution.objects.filter(text_evidence=self.letter).order_by(
            "start"
        )
        self.assertEqual(
            [
                (row.person, source.text[row.start : row.end], row.confirmed)
                for row in rows
            ],
            list(excerpts),
        )
        original = TextEvidence.objects.get(pk=self.letter.pk)
        self.assertEqual(original.body, self.letter.body)
        self.assertEqual(original.sha256, self.letter.sha256)

    def test_attribution_requires_deliberate_current_replacement(self):
        url = self._attribution_url(self.letter)
        source = get_writing_source(self.case, "text", self.letter.pk)
        data = {"person": self.person.pk, "source_version": source.version}
        self.assertEqual(
            self.client.post(url, data | {"scope": "passage"}).status_code, 400
        )
        self.assertEqual(
            self.client.post(
                url, data | {"scope": "entire", "confirmed": "on"}
            ).status_code,
            302,
        )
        change = self.client.get(url + "?q=letters&page=2")
        self.assertIn("q=letters&page=2#source-", change.context["source_list_url"])
        edit = change.context["attributions"][0]["change_url"]
        data.update(scope="entire", person=self.other_writer.pk)
        self.assertContains(
            self.client.post(url, data), "Change attribution", status_code=409
        )
        editing = self.client.get(edit)
        self.assertNotContains(editing, 'name="scope"')
        self.assertNotContains(editing, 'name="excerpt"')
        self.assertFalse(editing.context["form"]["confirmed"].value())
        revision = editing.context["form"]["replace_revision"].value()
        data.pop("scope")
        data.update(replace_revision=revision)
        self.assertEqual(self.client.post(edit, data).status_code, 302)
        self.assertContains(
            self.client.post(edit, data | {"person": self.person.pk}),
            "Change attribution",
            status_code=409,
        )
        replacement = WrittenAttribution.objects.get()
        self.assertEqual(replacement.person, self.other_writer)
        self.assertFalse(replacement.confirmed)
        self.login("owner")
        blocked = self.client.get(
            reverse("people:delete", args=[self.case.pk, self.other_writer.pk])
        )
        self.assertContains(blocked, "Retained writing attributions")
        self.assertNotContains(blocked, "Permanently delete person")

    def test_reference_management_checks_case_and_role(self):
        self.assertEqual(
            self.client.get(self._attribution_url(self.foreign)).status_code, 404
        )
        self.login("viewer")
        self.assertEqual(self.client.get(self.search).status_code, 403)
        self.assertEqual(
            self.client.get(self._attribution_url(self.letter)).status_code, 403
        )

    def test_recorded_email_can_be_selected_without_reassigning_its_writer(self):
        self.person.email = "writer@example.test"
        self.person.save(update_fields=["email"])
        email = EmailMessage()
        email["From"] = "Recorded writer <writer@example.test>"
        email["To"] = "recipient@example.test"
        email["Subject"] = "Retained letter"
        email.set_content(
            "We received the packet this morning and placed it by the second door.\n"
        )
        document = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Retained mail",
            file=SimpleUploadedFile("retained.eml", email.as_bytes()),
        )
        extraction, _ = start_run(
            self.users["owner"],
            self.case.pk,
            "native_text",
            [{"kind": "document", "id": str(document.pk)}],
        )
        process_run(extraction.pk)
        extraction.refresh_from_db()
        self.assertEqual(extraction.status, AnalysisRun.Status.COMPLETE)
        passage = extraction.result.passages.get()
        source_list = self.client.get(
            reverse("people:written_attribution_list", args=[self.case.pk]),
            {"kind": "passage", "source": document.pk},
        )
        attribution_url = reverse(
            "people:written_attribution", args=[self.case.pk, "passage", passage.pk]
        )
        self.assertContains(source_list, attribution_url)
        self.assertContains(self.client.get(attribution_url), "Compare this email")
        picker = self.client.get(self.search, {"recorded": passage.pk})
        self.assertEqual(picker.context["selected_keys"], {f"recorded:{passage.pk}"})
        queued = self.client.post(
            self.search, self.payload | {"sources": f"recorded:{passage.pk}"}
        )
        self.assertEqual(queued.status_code, 302)
        run = AnalysisRun.objects.get(submission_id=self.payload["submission_id"])
        snapshot = run.inputs[0]
        self.assertEqual(snapshot["written"]["attribution"], "recorded")
        self.assertEqual(snapshot["written"]["person_id"], str(self.person.pk))
        self.assertEqual(snapshot["evidence_id"], str(document.pk))
        self.assertFalse(WrittenAttribution.objects.exists())
        reopened = self.client.get(self.search, {"from_run": run.pk})
        self.assertEqual(reopened.context["selected_keys"], {f"recorded:{passage.pk}"})
