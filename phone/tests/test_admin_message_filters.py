from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.tests.testing import verify_test_email
from cases.models import CaseMembership
from core.tests.testing import EvidenceTestMixin
from document.models import DocumentEvidence
from people.models import Person
from phone.models import CommunicationContext, TextMessageEvidence


class TextMessageAdminFilterTests(EvidenceTestMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.operator = get_user_model().objects.create_superuser(
            username="message-admin", email="message-admin@example.test", password=None
        )
        verify_test_email(cls.operator)
        CaseMembership.objects.create(case=cls.case, user=cls.operator)
        cls.recipient = Person.objects.create(
            case=cls.case, first_name="Synthetic peer"
        )
        cls.hidden = Person.objects.create(
            case=cls.other_case, first_name="Hidden participant"
        )

    def setUp(self):
        super().setUp()
        self.url = reverse("admin:phone_textmessageevidence_changelist")
        self.client.force_login(self.operator)

    def group_message(self):
        source = self.create_evidence(DocumentEvidence)
        message = self.create_evidence(
            TextMessageEvidence, group_source=source, recipient=None
        )
        CommunicationContext.objects.create(
            case=self.case,
            message=message,
            source_document=source,
            source_sha256=source.sha256,
            source_row=1,
            source_start=0,
            source_end=source.byte_size,
            parser_version="imessage-csv-v1",
            timezone="UTC",
            raw_sender="synthetic-group-member",
        )
        return message

    def assert_matches(self, filters, expected):
        response = self.client.get(self.url, filters)
        self.assertEqual(response.status_code, 200)
        self.assertCountEqual(response.context["cl"].result_list, expected)

    def test_filters_use_reported_participants_and_current_case_access(self):
        sent = self.create_evidence(TextMessageEvidence, recipient=self.recipient)
        archived_reply = self.create_evidence(
            TextMessageEvidence,
            sender=self.recipient,
            is_archived=True,
            archive_changed_at=timezone.now(),
            archive_changed_by=self.operator,
        )
        group = self.group_message()
        self.create_evidence(
            TextMessageEvidence,
            case=self.other_case,
            uploaded_by=self.outsider,
            sender=self.hidden,
            recipient=self.hidden,
        )
        inconsistent = self.create_evidence(TextMessageEvidence)
        TextMessageEvidence.objects.filter(pk=inconsistent.pk).update(
            sender=self.hidden
        )

        response = self.client.get(self.url)
        self.assertContains(response, "By sender")
        self.assertContains(response, "By conversation pair")
        self.assertNotContains(response, self.hidden.first_name)
        choices = {
            spec.parameter_name: spec.lookup_choices
            for spec in response.context["cl"].filter_specs
            if spec.title in {"sender", "conversation pair"}
        }
        self.assertEqual(len(choices["sender"]), 2)
        self.assertEqual(len(choices["conversation_pair"]), 1)
        for options in choices.values():
            for _, label in options:
                self.assertIn(self.case.name, label)

        pair = f"{self.person.pk},{self.recipient.pk}"
        self.assert_matches({"sender": self.person.pk}, [sent, group])
        self.assert_matches({"sender": self.hidden.pk}, [])
        self.assert_matches({"conversation_pair": pair}, [sent, archived_reply])
        self.assert_matches(
            {"conversation_pair": f"{self.recipient.pk},{self.person.pk}"},
            [sent, archived_reply],
        )
        self.assert_matches(
            {"conversation_pair": pair, "is_archived__exact": "1"}, [archived_reply]
        )

    def test_invalid_or_stale_filter_never_widens_a_group_only_list(self):
        group = self.group_message()
        self.assert_matches({}, [group])
        for filters in (
            {"sender": ""},
            {"sender": "invalid"},
            {"sender": str(uuid4())},
            {"conversation_pair": "invalid"},
            {"conversation_pair": f"{self.person.pk},{self.recipient.pk}"},
        ):
            with self.subTest(filters=filters):
                self.assert_matches(filters, [])

    def test_duplicate_choice_labels_include_person_ids(self):
        same_name = Person.objects.create(
            case=self.case, first_name=self.person.first_name
        )
        for sender in (self.person, same_name):
            self.create_evidence(
                TextMessageEvidence, sender=sender, recipient=self.recipient
            )

        response = self.client.get(self.url)
        for spec in response.context["cl"].filter_specs:
            if spec.title not in {"sender", "conversation pair"}:
                continue
            labels = [label for _, label in spec.lookup_choices]
            self.assertEqual(len(set(labels)), 2)
            for sender in (self.person, same_name):
                self.assertEqual(sum(str(sender.pk) in label for label in labels), 1)

    @override_settings(DEBUG=True)
    def test_bulk_deletion_confirms_only_messages_matching_the_pair(self):
        sent = self.create_evidence(TextMessageEvidence, recipient=self.recipient)
        reply = self.create_evidence(TextMessageEvidence, sender=self.recipient)
        retained = self.create_evidence(TextMessageEvidence)
        filters = {"conversation_pair": f"{self.person.pk},{self.recipient.pk}"}
        selection = {
            "action": "delete_selected",
            "_selected_action": str(sent.pk),
            "select_across": "1",
        }
        review = self.client.post(self.url, selection, query_params=filters)
        self.assertEqual(review.status_code, 200)
        self.assertCountEqual(review.context["items"], [sent, reply])
        self.assertCountEqual(
            TextMessageEvidence.objects.all(), [sent, reply, retained]
        )

        response = self.client.post(
            self.url,
            selection
            | {
                "post": "yes",
                "confirm": "yes",
                "revision": review.context["revisions"],
            },
            query_params=filters,
        )
        self.assertEqual(response.status_code, 302)
        self.assertCountEqual(TextMessageEvidence.objects.all(), [retained])
