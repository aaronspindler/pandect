from django.contrib.admin.models import ADDITION, CHANGE, LogEntry
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse

from accounts.tests.testing import verify_test_email
from cases.models import Case, CaseMembership
from cases.tests.records import RecordAdminContract
from geo.models import PersonLocationEvidence
from people.models import Person


class PersonAdminTests(RecordAdminContract, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = cls.staff("owner")
        cls.viewer = cls.staff("viewer")
        cls.editor = cls.staff("editor")
        cls.outsider = cls.staff("outsider")
        cls.superuser = get_user_model().objects.create_superuser(
            username="operator", email="operator@example.com", password=None
        )
        verify_test_email(cls.superuser)
        cls.case = Case.objects.create(owner=cls.owner)
        cls.other_case = Case.objects.create(owner=cls.outsider)
        cls.viewer_membership = CaseMembership.objects.create(
            case=cls.case, user=cls.viewer
        )
        cls.editor_membership = CaseMembership.objects.create(
            case=cls.case, user=cls.editor, role=CaseMembership.Role.EDITOR
        )
        CaseMembership.objects.create(case=cls.other_case, user=cls.editor)
        cls.person = Person.objects.create(
            case=cls.case,
            first_name="Alex",
            last_name="Example",
            email="alex@example.com",
            phone_number="+1 202-555-0100",
        )
        cls.other_person = Person.objects.create(
            case=cls.other_case, first_name="Hidden", email="hidden@example.com"
        )
        LogEntry.objects.log_actions(
            user_id=cls.owner.pk,
            queryset=Person.objects.filter(pk=cls.person.pk),
            action_flag=ADDITION,
            change_message="Synthetic person creation",
        )

    @staticmethod
    def staff(username):
        user = get_user_model().objects.create_user(username=username, is_staff=True)
        verify_test_email(user)
        user.user_permissions.set(
            Permission.objects.filter(content_type__app_label__in=("people", "cases"))
        )
        return user

    @staticmethod
    def url(action="changelist", person=None):
        return reverse(
            f"admin:people_person_{action}", args=[person.pk] if person else None
        )

    def data(self, **overrides):
        return {
            "case": self.case.pk,
            "first_name": "Alex",
            "_save": "Save",
            **overrides,
        }

    def test_admin_requires_authenticated_active_staff(self):
        for user in (None, self.owner):
            if user:
                user.is_staff = False
                user.save()
                self.client.force_login(user)
            for action, person in (
                ("changelist", None),
                ("add", None),
                ("change", self.person),
            ):
                with self.subTest(user=user, action=action):
                    for method in (self.client.get, self.client.post):
                        self.assertEqual(
                            method(self.url(action, person)).status_code, 302
                        )
        self.owner.is_staff = True
        self.owner.is_active = False
        self.owner.save()
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(self.url()).status_code, 302)

    def test_retained_person_location_blocks_individual_admin_deletion(self):
        item = PersonLocationEvidence.objects.create(
            case=self.case,
            uploaded_by=self.owner,
            person=self.person,
            title="Synthetic reported location",
            address="Synthetic harbour office",
        )
        self.client.force_login(self.owner)
        url = self.url("delete", self.person)
        confirmation = self.client.get(url)
        self.assertEqual(confirmation.status_code, 200)
        self.assertTrue(confirmation.context["protected"])
        response = self.client.post(url, {"post": "yes"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(Person.objects.filter(pk=self.person.pk).exists())
        self.assertTrue(PersonLocationEvidence.objects.filter(pk=item.pk).exists())

    def test_staff_without_person_permissions_cannot_access_admin(self):
        self.owner.user_permissions.remove(
            *Permission.objects.filter(content_type__app_label="people")
        )
        self.client.force_login(self.owner)
        for action, person in (
            ("changelist", None),
            ("add", None),
            ("change", self.person),
            ("history", self.person),
            ("delete", self.person),
        ):
            with self.subTest(action=action):
                for method in (self.client.get, self.client.post):
                    self.assertEqual(method(self.url(action, person)).status_code, 403)

    def test_lists_and_searches_are_case_scoped_without_duplicates(self):
        for user, expected in (
            (self.owner, [self.person]),
            (self.viewer, [self.person]),
            (self.editor, [self.person, self.other_person]),
            (self.outsider, [self.other_person]),
            (self.superuser, []),
        ):
            with self.subTest(user=user):
                self.client.force_login(user)
                response = self.client.get(self.url())
                self.assertEqual(response.status_code, 200)
                self.assertCountEqual(response.context["cl"].queryset, expected)
                self.assertNotContains(response, 'name="action"')
                response = self.client.get(self.url(), {"q": "hidden@example.com"})
                self.assertCountEqual(
                    response.context["cl"].queryset,
                    [person for person in expected if person == self.other_person],
                )

    def test_search_supports_names_email_and_phone(self):
        self.client.force_login(self.owner)
        for query in ("Alex", "Example", "alex@example.com", "555-0100"):
            with self.subTest(query=query):
                response = self.client.get(self.url(), {"q": query})
                self.assertEqual(list(response.context["cl"].queryset), [self.person])

    def test_view_only_permission_allows_reading_but_not_writing(self):
        self.viewer.user_permissions.set(
            Permission.objects.filter(
                content_type__app_label="people", codename="view_person"
            )
        )
        self.client.force_login(self.viewer)
        response = self.client.get(self.url("change", self.person))
        self.assertContains(response, "alex@example.com")
        self.assertFalse(response.context["has_change_permission"])
        self.assertNotContains(response, 'name="_save"')
        response = self.client.get(self.url("history", self.person))
        self.assertContains(response, "Synthetic person creation")
        self.assertEqual(
            self.client.post(self.url("change", self.person), self.data()).status_code,
            403,
        )
        self.assertEqual(self.client.get(self.url("add")).status_code, 403)

    def test_viewer_cannot_write_even_with_all_model_permissions(self):
        self.client.force_login(self.viewer)
        for action, person in (
            ("add", None),
            ("change", self.person),
            ("delete", self.person),
        ):
            with self.subTest(action=action):
                self.assertEqual(
                    self.client.post(
                        self.url(action, person), self.data(post="yes")
                    ).status_code,
                    403,
                )
        self.person.refresh_from_db()
        self.assertEqual(self.person.email, "alex@example.com")

    def test_owner_and_editor_can_create_and_edit_with_audit_history(self):
        for user in (self.owner, self.editor):
            with self.subTest(user=user):
                self.client.force_login(user)
                response = self.client.post(
                    self.url("add"), self.data(email="new@example.com")
                )
                self.assertRedirects(response, self.url())
                person = Person.objects.latest("created_at")
                self.assertEqual(person.case, self.case)
                self.assertEqual(person.email, "new@example.com")
                person.notes = "Earlier observation"
                person.save()
                form_page = self.client.get(self.url("change", person))
                self.assertContains(form_page, "Earlier observation")
                self.assertNotContains(form_page, 'name="notes"')
                response = self.client.post(
                    self.url("change", person),
                    self.data(address="Updated value", notes="Forged notes"),
                )
                self.assertRedirects(response, self.url())
                person.refresh_from_db()
                self.assertEqual(person.address, "Updated value")
                self.assertEqual(person.notes, "Earlier observation")
                self.assertCountEqual(
                    LogEntry.objects.filter(
                        object_id=str(person.pk), user=user
                    ).values_list("action_flag", flat=True),
                    [ADDITION, CHANGE],
                )

    def test_admin_rejects_empty_identity_and_invalid_email(self):
        self.client.force_login(self.owner)
        for values, field in (
            ({"first_name": " \t"}, "__all__"),
            ({"email": "invalid"}, "email"),
        ):
            with self.subTest(values=values):
                response = self.client.post(self.url("add"), self.data(**values))
                self.assertEqual(response.status_code, 200)
                self.assertIn(field, response.context["adminform"].form.errors)
        self.assertEqual(Person.objects.count(), 2)

    @property
    def record(self):
        return self.person

    @property
    def other_record(self):
        return self.other_person

    def test_case_deletion_requires_person_delete_permission_and_cascades(self):
        permission = Permission.objects.get(
            content_type__app_label="people", codename="delete_person"
        )
        self.owner.user_permissions.remove(permission)
        self.client.force_login(self.owner)
        url = reverse("admin:cases_case_delete", args=[self.case.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("person", response.context["perms_lacking"])
        self.assertEqual(self.client.post(url, {"post": "yes"}).status_code, 403)
        self.assertTrue(Person.objects.filter(pk=self.person.pk).exists())
        self.owner.user_permissions.add(permission)
        self.client.force_login(self.owner)
        revision = self.client.get(url).wsgi_request.case_deletion_revision
        response = self.client.post(url, {"post": "yes", "revision": revision})
        self.assertRedirects(response, reverse("admin:cases_case_changelist"))
        self.assertFalse(Case.objects.filter(pk=self.case.pk).exists())
        self.assertFalse(Person.objects.filter(pk=self.person.pk).exists())
        self.assertTrue(Person.objects.filter(pk=self.other_person.pk).exists())
