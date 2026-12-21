from uuid import uuid4

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from cases.models import CaseMembership
from core.analysis.services import start_run
from core.analysis.worker import process_run
from core.case_search.tests.fixtures import indexed
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from geo.models import PersonLocationEvidence
from people.models import Person
from phone.models import (
    CallEvidenceAttachment,
    CommunicationContext,
    FaceTimeEvidence,
    PhoneCallEvidence,
    TextMessageEvidence,
)
from text.models import TextEvidence


class RelatedEvidenceTests(EvidenceViewTestMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.peer = Person.objects.create(case=cls.case, first_name="Peer")
        cls.foreign_person = Person.objects.create(
            case=cls.other_case, first_name="Foreign person"
        )

    def communication(self, model=TextMessageEvidence, **changes):
        values = {
            "case": self.case,
            "uploaded_by": self.users["owner"],
            "title": "Related communication",
            "sender": self.person,
            "recipient": self.peer,
        }
        if model is TextMessageEvidence:
            values["body"] = "Synthetic message"
        return model.objects.create(**(values | changes))

    def person_url(self):
        return reverse("people:detail", args=[self.case.pk, self.person.pk])

    def test_explicit_associations_and_self_message_have_distinct_roles(self):
        sent = self.communication(title="Outgoing")
        received = self.communication(
            PhoneCallEvidence,
            title="Incoming call",
            sender=self.peer,
            recipient=self.person,
        )
        self_message = self.communication(
            FaceTimeEvidence, title="Self call", recipient=self.person
        )
        location = PersonLocationEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Reported location",
            person=self.person,
            address="Synthetic location",
        )
        self.communication(sender=self.peer, recipient=self.peer, title="Unrelated")
        TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Synthetic person mentioned",
            body="Synthetic person is mentioned without an explicit relationship.",
        )
        for role in ("owner", "editor", "viewer"):
            self.login(role)
            response = self.client.get(self.url("list"), {"person": self.person.pk})
            rows = response.context["rows"]
            self.assertEqual(
                {row["id"]: row["association"] for row in rows},
                {
                    sent.pk: "Sender",
                    received.pk: "Recipient",
                    self_message.pk: "Both",
                    location.pk: "Location",
                },
            )
            self.assertEqual(len(rows), 4)
            self.assertNotContains(response, "Unrelated")
            self.assertNotContains(response, "Synthetic person mentioned")

    def test_person_rows_distinguish_destinations_without_guessing_group_members(self):
        self.login("viewer")
        self.communication()
        self.communication(sender=self.peer, recipient=self.person)
        self.communication(recipient=self.person)
        source = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Group export",
            file=SimpleUploadedFile(
                "group.csv", b"Sender ID,Text\nsender-1,Hello\n", "text/csv"
            ),
        )
        group = self.communication(group_source=source, recipient=None, body="Hello")
        self.assertNotContains(self.client.get(self.person_url()), "Group chat")
        CommunicationContext.objects.create(
            case=self.case,
            message=group,
            primary_message=group,
            source_document=source,
            source_sha256=source.sha256,
            source_row=1,
            source_start=15,
            source_end=29,
            parser_version="imessage-csv-v1",
            timezone="UTC",
            raw_sender="sender-1",
        )
        profile = self.client.get(self.person_url())
        self.assertContains(profile, "Sender · To Peer", count=1)
        self.assertContains(profile, "Recipient · From Peer", count=1)
        self.assertContains(profile, "Sender · To Group chat", count=1)
        self.assertContains(profile, " · Both", count=1)
        self.assertNotContains(profile, "sender-1")

    def test_foreign_invalid_and_corrupt_relationships_are_excluded(self):
        self.login("owner")
        for value in (self.foreign_person.pk, uuid4(), "invalid"):
            self.assertEqual(
                self.client.get(self.url("list"), {"person": value}).status_code,
                404,
            )
        corrupted = self.communication(title="Corrupted relationship")
        TextMessageEvidence.objects.filter(pk=corrupted.pk).update(
            recipient=self.foreign_person
        )
        response = self.client.get(self.url("list"), {"person": self.person.pk})
        self.assertEqual(response.context["page_obj"].paginator.count, 0)
        self.assertNotContains(self.client.get(self.person_url()), "Foreign person")
        for role in ("viewer", "outsider"):
            self.login(role)
            if role == "viewer":
                CaseMembership.objects.filter(
                    case=self.case, user=self.users[role]
                ).delete()
            self.assertEqual(self.client.get(self.person_url()).status_code, 404)
            self.assertEqual(
                self.client.get(
                    self.url("list"), {"person": self.person.pk}
                ).status_code,
                404,
            )

    def test_person_detail_excludes_archived_and_paginates_independently(self):
        for index in range(27):
            self.communication(title=f"Communication {index:02}")
        archived = TextMessageEvidence.objects.order_by("created_at").first()
        TextMessageEvidence.objects.filter(pk=archived.pk).update(
            is_archived=True,
            archive_changed_at=timezone.now(),
            archive_changed_by=self.users["owner"],
        )
        self.login("viewer")
        response = self.client.get(
            self.person_url(), {"evidence_page": 2, "poi_page": 3, "page": 4}
        )
        self.assertEqual(response.status_code, 200)
        related = response.context["related_evidence"]
        self.assertEqual(related["page_obj"].paginator.count, 26)
        self.assertEqual(related["page_obj"].number, 2)
        self.assertEqual(len(related["rows"]), 1)
        self.assertNotEqual(related["rows"][0]["id"], archived.pk)
        self.assertContains(response, "poi_page=3")
        self.assertContains(response, "page=4")
        self.assertContains(response, "Related findings")
        self.assertIn(f"person={self.person.pk}", related["rows"][0]["url"])
        row = related["rows"][0]
        original = self.client.get(row["url"])
        self.assertContains(original, "Back to person")
        self.assertEqual(
            original.context["citation_back_url"],
            f"{self.person_url()}?page=4&poi_page=3&evidence_page=2#evidence-text-message-{row['id']}",
        )
        self.assertContains(response, f'id="evidence-text-message-{row["id"]}"')

    def test_original_return_restores_the_filtered_person_and_rechecks_access(self):
        self.communication()
        self.login("viewer")
        page = self.client.get(
            self.person_url(),
            {
                "q": "Case + record",
                "page": "3",
                "next": "//example.test",
                "source_return": "forged",
            },
        )
        link = page.context["related_evidence"]["rows"][0]["url"]
        original = self.client.get(link)
        back = original.context["citation_back_url"]
        self.assertEqual(
            back.split("#")[0], self.person_url() + "?q=Case+%2B+record&page=3"
        )
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        self.assertEqual(self.client.get(link).status_code, 404)
        self.assertEqual(self.client.get(back).status_code, 404)

    def test_person_original_round_trip_preserves_local_case_search(self):
        self.communication()
        self.login("viewer")
        search = reverse(
            "core:search:results",
            args=[self.case.pk],
            query={"q": "Synthetic", "type": "person", "local_only": 1},
        )
        profile = self.client.get(search).context["exact_rows"][0]["url"]
        page = self.client.get(profile + "&evidence_page=1")
        original = self.client.get(page.context["related_evidence"]["rows"][0]["url"])
        restored = self.client.get(original.context["citation_back_url"])
        self.assertContains(restored, "Back to case search")
        self.assertEqual(restored.context["citation_back_url"], search)
        self.assertEqual(restored.wsgi_request.GET["evidence_page"], "1")

    def test_reader_and_search_preserve_person_filter(self):
        selected = self.communication(title="Needle")
        other = self.communication(
            sender=self.peer, recipient=self.peer, title="Needle other"
        )
        self.enterContext(
            indexed(
                self.case,
                [("original", "text-message", item.pk) for item in (selected, other)],
            )
        )
        self.login("viewer")
        params = {
            "person": str(self.person.pk),
            "q": "Needle",
            "state": "all",
            "type": "text-message",
        }
        response = self.client.get(self.url("list"), params)
        self.assertEqual(response.context["page_obj"].paginator.count, 1)
        reader = self.client.get(response.context["rows"][0]["url"])
        self.assertEqual(reader.context["item"], selected)
        self.assertEqual(reader.context["selected_person"], self.person)
        self.assertIn(f"person={self.person.pk}", reader.context["list_url"])
        self.assertContains(reader, 'name="person"')

    def test_unrelated_type_filter_returns_empty_collection(self):
        self.login("owner")
        response = self.client.get(
            self.url("list"), {"person": self.person.pk, "type": "document"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["page_obj"].paginator.count, 0)

    def test_related_findings_require_the_finding_to_cite_related_evidence(self):
        message = self.communication(body="linked@example.test")
        unrelated = TextEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            title="Unrelated text",
            body="unrelated@example.test",
        )
        run, _ = start_run(
            self.users["owner"],
            self.case.pk,
            "entities",
            [
                {"kind": "text-message", "id": str(message.pk)},
                {"kind": "text", "id": str(unrelated.pk)},
            ],
        )
        process_run(run.pk)
        self.login("viewer")
        response = self.client.get(self.person_url())
        self.assertContains(response, "linked@example.test")
        self.assertNotContains(response, "unrelated@example.test")
        self.assertEqual(
            response.context["related_findings"]["page_obj"].paginator.count, 1
        )
        row = response.context["related_findings"]["rows"][0]
        for url in (row["url"], row["sources"][0]["url"]):
            result = self.client.get(url)
            self.assertContains(result, "Back to person")
            self.assertEqual(
                result.context["citation_back_url"],
                f"{self.person_url()}#finding-{row['id']}",
            )

    def test_call_addition_findings_keep_their_precise_source(self):
        call = self.communication(PhoneCallEvidence)
        additions = [
            CallEvidenceAttachment.objects.create(
                case=self.case,
                uploaded_by=self.users["owner"],
                phone_call=call,
                transcript=f"{name}@example.test",
            )
            for name in ("first", "second")
        ]
        for attachment in additions:
            run, _ = start_run(
                self.users["owner"],
                self.case.pk,
                "entities",
                [
                    {
                        "kind": "phone-call",
                        "id": str(call.pk),
                        "attachment_id": str(attachment.pk),
                    }
                ],
            )
            process_run(run.pk)
        self.login("viewer")
        response = self.client.get(self.person_url())
        self.assertEqual(
            response.context["related_evidence"]["page_obj"].paginator.count, 1
        )
        self.assertEqual(
            response.context["related_findings"]["page_obj"].paginator.count, 2
        )
        self.assertContains(response, "first@example.test")
        self.assertContains(response, "second@example.test")
