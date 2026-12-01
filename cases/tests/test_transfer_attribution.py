from uuid import uuid4

from allauth.account.models import EmailAddress
from django.contrib.auth import authenticate, get_user_model
from django.db import IntegrityError, transaction
from django.http import Http404
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import HistoricalActor
from accounts.tests.testing import verify_test_email
from cases.deletion import delete_case_record
from cases.models import Case, CaseMembership
from cases.permissions import get_case
from cases.transfer_attribution import actor_records, export_actor, import_actors
from core.models import ImportantItem, ImportantNote
from text.models import TextEvidence


class TransferAttributionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.users = get_user_model().objects
        cls.owner = cls.users.create_superuser(username="destination-owner")
        verify_test_email(cls.owner)
        cls.real_actor = cls.users.create_user(username="same-name", password="secret")
        cls.case = Case.objects.create(name="Imported case", owner=cls.owner)
        cls.other_case = Case.objects.create(name="Another case", owner=cls.owner)
        cls.key = str(cls.real_actor.pk)
        cls.actor = cls.users.get(
            pk=import_actors(cls.case, [{"key": cls.key, "label": "same-name"}])[
                cls.key
            ]
        )

    def test_source_account_match_is_inert_and_reexport_preserves_the_label(self):
        self.assertNotEqual(self.actor.pk, self.real_actor.pk)
        self.assertNotEqual(self.actor.get_username(), self.real_actor.get_username())
        self.assertEqual(
            self.actor.history_display_name(self.case), "same-name (imported)"
        )
        self.assertEqual(self.real_actor.history_display_name(self.case), "same-name")
        self.assertEqual(
            self.actor.history_display_name(self.other_case), "Imported investigator"
        )
        self.assertEqual(
            export_actor(self.actor, self.case), {"key": self.key, "label": "same-name"}
        )
        self.assertNotEqual(
            export_actor(self.real_actor, self.case)["key"],
            self.key,
        )
        with self.assertRaises(ValueError):
            export_actor(self.actor, self.other_case)
        self.assertFalse(self.actor.is_active)
        self.assertFalse(self.actor.has_usable_password())
        self.assertFalse(self.actor.email)
        self.assertFalse(self.case.memberships.exists())
        self.assertIsNone(authenticate(username=self.actor.username, password="secret"))
        with self.assertRaises(Http404):
            get_case(self.actor, self.case.pk)

    def test_imported_labels_are_distinct_by_key_and_invalid_records_are_rejected(self):
        first, second = str(uuid4()), str(uuid4())
        actors = [{"key": first, "label": "Alex"}, {"key": second, "label": "Alex"}]
        imported = import_actors(self.other_case, actors)
        self.assertNotEqual(imported[first], imported[second])
        self.assertEqual(
            set(self.other_case.history_actors.values_list("label", flat=True)),
            {"Alex"},
        )
        for invalid in (
            [actors[0], actors[0]],
            [{"key": "not-a-uuid", "label": "Alex"}],
            [{"key": first, "label": "Alex\nOther"}],
            [{"key": first, "label": "Alex", "email": "private@example.test"}],
        ):
            with self.assertRaises(ValueError):
                actor_records(invalid)

    def test_database_rejects_activity_credentials_and_case_grants(self):
        rows = self.users.filter(pk=self.actor.pk)
        for fields in (
            {"is_historical_actor": False},
            {"is_active": True},
            {"is_staff": True},
            {"is_superuser": True},
            {"email": "sample@example.test"},
            {"password": self.real_actor.password},
        ):
            with self.subTest(fields=tuple(fields)):
                with self.assertRaises(IntegrityError), transaction.atomic():
                    rows.update(**fields)

        with self.assertRaises(IntegrityError), transaction.atomic():
            Case.objects.filter(pk=self.other_case.pk).update(owner_id=self.actor.pk)
        with self.assertRaises(IntegrityError), transaction.atomic():
            CaseMembership.objects.create(case=self.other_case, user=self.actor)
        with self.assertRaises(IntegrityError), transaction.atomic():
            EmailAddress.objects.create(
                user=self.actor, email="sample@example.test", verified=True
            )

    def test_global_admin_and_account_selectors_hide_the_historical_identity(self):
        self.client.force_login(self.owner)
        for url in (
            reverse("admin:accounts_user_changelist"),
            reverse("admin:accounts_user_change", args=[self.actor.pk]),
            reverse("admin:account_emailaddress_add"),
            reverse("admin:cases_case_change", args=[self.case.pk]),
        ):
            with self.subTest(url=url):
                response = self.client.get(url, follow=True)
                self.assertNotContains(response, self.actor.username)
                self.assertNotContains(response, f'value="{self.actor.pk}"')

    def test_private_readers_render_the_original_label_and_escape_markup(self):
        key = str(uuid4())
        actor_id = import_actors(self.case, [{"key": key, "label": "<Alex>"}])[key]
        evidence = TextEvidence.objects.create(
            case=self.case, uploaded_by_id=actor_id, title="Original", body="Source"
        )
        item = ImportantItem.objects.create(
            case=self.case,
            evidence_kind="text",
            evidence_id=evidence.pk,
            marked_at=timezone.now(),
            marked_by_id=actor_id,
        )
        ImportantNote.objects.create(
            item=item, author_id=actor_id, body="Historical note"
        )
        url = reverse("core:important:notes", args=[self.case.pk, item.pk])
        self.client.force_login(self.owner)
        response = self.client.get(url)
        self.assertContains(response, "&lt;Alex&gt; (imported)")
        self.assertNotContains(response, "<Alex>")
        self.assertNotContains(response, self.users.get(pk=actor_id).username)

        verify_test_email(self.real_actor)
        self.client.force_login(self.real_actor)
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_case_deletion_releases_only_its_unreferenced_actor_ids(self):
        TextEvidence.objects.create(
            case=self.case, uploaded_by=self.actor, title="Original", body="Source"
        )
        key = str(uuid4())
        other_actor = import_actors(self.other_case, [{"key": key, "label": "Alex"}])[
            key
        ]
        case_id = self.case.pk
        delete_case_record(self.case, case_id)
        self.assertFalse(self.users.filter(pk=self.actor.pk).exists())
        self.assertTrue(self.users.filter(pk=self.real_actor.pk).exists())
        self.assertTrue(self.users.filter(pk=other_actor).exists())
        self.assertFalse(HistoricalActor.objects.filter(case_id=case_id).exists())

    def test_case_deletion_leaves_an_actor_with_a_surviving_reference(self):
        retained = TextEvidence.objects.create(
            case=self.other_case,
            uploaded_by=self.actor,
            title="Original",
            body="Source",
        )
        delete_case_record(self.case, self.case.pk)
        self.assertTrue(TextEvidence.objects.filter(pk=retained.pk).exists())
        self.actor.refresh_from_db()
        self.assertEqual(
            self.actor.history_display_name(self.other_case), "Imported investigator"
        )
