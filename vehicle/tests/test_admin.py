from django.contrib.admin.models import ADDITION, CHANGE, LogEntry
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse

from accounts.tests.testing import verify_test_email
from cases.models import Case, CaseMembership
from cases.tests.records import RecordAdminContract
from vehicle.models import Vehicle


class VehicleAdminTests(RecordAdminContract, TestCase):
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
        cls.vehicle = Vehicle.objects.create(
            case=cls.case,
            make="Example Motors",
            model="Hatchback",
            license_plate="SYN-001",
            vin="SYNTHETIC-VIN-001",
        )
        cls.other_vehicle = Vehicle.objects.create(
            case=cls.other_case, make="Hidden", license_plate="HIDDEN-001"
        )
        LogEntry.objects.log_actions(
            user_id=cls.owner.pk,
            queryset=Vehicle.objects.filter(pk=cls.vehicle.pk),
            action_flag=ADDITION,
            change_message="Synthetic vehicle creation",
        )

    @staticmethod
    def staff(username):
        user = get_user_model().objects.create_user(username=username, is_staff=True)
        verify_test_email(user)
        user.user_permissions.set(
            Permission.objects.filter(content_type__app_label__in=("vehicle", "cases"))
        )
        return user

    @staticmethod
    def url(action="changelist", vehicle=None):
        return reverse(
            f"admin:vehicle_vehicle_{action}", args=[vehicle.pk] if vehicle else None
        )

    def data(self, **overrides):
        return {
            "case": self.case.pk,
            "make": "Example Motors",
            "_save": "Save",
            **overrides,
        }

    def test_admin_requires_authenticated_active_staff(self):
        for user in (None, self.owner):
            if user:
                user.is_staff = False
                user.save()
                self.client.force_login(user)
            for action, vehicle in (
                ("changelist", None),
                ("add", None),
                ("change", self.vehicle),
            ):
                with self.subTest(user=user, action=action):
                    for method in (self.client.get, self.client.post):
                        self.assertEqual(
                            method(self.url(action, vehicle)).status_code, 302
                        )
        self.owner.is_staff = True
        self.owner.is_active = False
        self.owner.save()
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(self.url()).status_code, 302)

    def test_staff_without_vehicle_permissions_cannot_access_admin(self):
        self.owner.user_permissions.remove(
            *Permission.objects.filter(content_type__app_label="vehicle")
        )
        self.client.force_login(self.owner)
        for action, vehicle in (
            ("changelist", None),
            ("add", None),
            ("change", self.vehicle),
            ("history", self.vehicle),
            ("delete", self.vehicle),
        ):
            with self.subTest(action=action):
                for method in (self.client.get, self.client.post):
                    self.assertEqual(method(self.url(action, vehicle)).status_code, 403)

    def test_lists_and_searches_are_case_scoped_without_duplicates(self):
        for user, expected in (
            (self.owner, [self.vehicle]),
            (self.viewer, [self.vehicle]),
            (self.editor, [self.vehicle, self.other_vehicle]),
            (self.outsider, [self.other_vehicle]),
            (self.superuser, []),
        ):
            with self.subTest(user=user):
                self.client.force_login(user)
                response = self.client.get(self.url())
                self.assertEqual(response.status_code, 200)
                self.assertCountEqual(response.context["cl"].queryset, expected)
                self.assertNotContains(response, 'name="action"')
                response = self.client.get(self.url(), {"q": "HIDDEN-001"})
                self.assertCountEqual(
                    response.context["cl"].queryset,
                    [vehicle for vehicle in expected if vehicle == self.other_vehicle],
                )

    def test_search_supports_make_model_plate_and_vin(self):
        self.client.force_login(self.owner)
        for query in ("Example Motors", "Hatchback", "SYN-001", "VIN-001"):
            with self.subTest(query=query):
                response = self.client.get(self.url(), {"q": query})
                self.assertEqual(list(response.context["cl"].queryset), [self.vehicle])

    def test_view_only_permission_allows_reading_but_not_writing(self):
        self.viewer.user_permissions.set(
            Permission.objects.filter(
                content_type__app_label="vehicle", codename="view_vehicle"
            )
        )
        self.client.force_login(self.viewer)
        response = self.client.get(self.url("change", self.vehicle))
        self.assertContains(response, "SYN-001")
        self.assertFalse(response.context["has_change_permission"])
        self.assertNotContains(response, 'name="_save"')
        response = self.client.get(self.url("history", self.vehicle))
        self.assertContains(response, "Synthetic vehicle creation")
        self.assertEqual(
            self.client.post(self.url("change", self.vehicle), self.data()).status_code,
            403,
        )
        self.assertEqual(self.client.get(self.url("add")).status_code, 403)

    def test_viewer_cannot_write_even_with_all_model_permissions(self):
        self.client.force_login(self.viewer)
        for action, vehicle in (
            ("add", None),
            ("change", self.vehicle),
            ("delete", self.vehicle),
        ):
            with self.subTest(action=action):
                self.assertEqual(
                    self.client.post(
                        self.url(action, vehicle), self.data(post="yes")
                    ).status_code,
                    403,
                )
        self.vehicle.refresh_from_db()
        self.assertEqual(self.vehicle.license_plate, "SYN-001")

    def test_owner_and_editor_can_create_and_edit_with_audit_history(self):
        for user in (self.owner, self.editor):
            with self.subTest(user=user):
                self.client.force_login(user)
                response = self.client.post(
                    self.url("add"), self.data(license_plate="SYN-NEW")
                )
                self.assertRedirects(response, self.url())
                vehicle = Vehicle.objects.latest("created_at")
                self.assertEqual(vehicle.case, self.case)
                self.assertEqual(vehicle.license_plate, "SYN-NEW")
                vehicle.notes = "Earlier observation"
                vehicle.save()
                form_page = self.client.get(self.url("change", vehicle))
                self.assertContains(form_page, "Earlier observation")
                self.assertNotContains(form_page, 'name="notes"')
                response = self.client.post(
                    self.url("change", vehicle),
                    self.data(color="Updated value", notes="Forged notes"),
                )
                self.assertRedirects(response, self.url())
                vehicle.refresh_from_db()
                self.assertEqual(vehicle.color, "Updated value")
                self.assertEqual(vehicle.notes, "Earlier observation")
                self.assertCountEqual(
                    LogEntry.objects.filter(
                        object_id=str(vehicle.pk), user=user
                    ).values_list("action_flag", flat=True),
                    [ADDITION, CHANGE],
                )

    def test_admin_rejects_empty_identity_and_invalid_year(self):
        self.client.force_login(self.owner)
        for values, field in (
            ({"make": " \t"}, "__all__"),
            ({"year": "not-a-year"}, "year"),
        ):
            with self.subTest(values=values):
                response = self.client.post(self.url("add"), self.data(**values))
                self.assertEqual(response.status_code, 200)
                self.assertIn(field, response.context["adminform"].form.errors)
        self.assertEqual(Vehicle.objects.count(), 2)

    @property
    def record(self):
        return self.vehicle

    @property
    def other_record(self):
        return self.other_vehicle

    def test_case_deletion_requires_vehicle_delete_permission_and_cascades(self):
        permission = Permission.objects.get(
            content_type__app_label="vehicle", codename="delete_vehicle"
        )
        self.owner.user_permissions.remove(permission)
        self.client.force_login(self.owner)
        url = reverse("admin:cases_case_delete", args=[self.case.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("vehicle", response.context["perms_lacking"])
        self.assertEqual(self.client.post(url, {"post": "yes"}).status_code, 403)
        self.assertTrue(Vehicle.objects.filter(pk=self.vehicle.pk).exists())
        self.owner.user_permissions.add(permission)
        self.client.force_login(self.owner)
        revision = self.client.get(url).wsgi_request.case_deletion_revision
        response = self.client.post(url, {"post": "yes", "revision": revision})
        self.assertRedirects(response, reverse("admin:cases_case_changelist"))
        self.assertFalse(Case.objects.filter(pk=self.case.pk).exists())
        self.assertFalse(Vehicle.objects.filter(pk=self.vehicle.pk).exists())
        self.assertTrue(Vehicle.objects.filter(pk=self.other_vehicle.pk).exists())
