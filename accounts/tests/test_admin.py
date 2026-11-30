from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.tests.testing import verify_test_email
from cases.models import Case


class IdentityAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.staff = users.create_user(username="delegated-staff", is_staff=True)
        cls.superuser = users.create_superuser(username="identity-administrator")
        cls.group = Group.objects.create(name="Delegated operators")
        cls.address = verify_test_email(cls.superuser)
        cls.staff_address = verify_test_email(cls.staff)
        cls.staff.user_permissions.set(
            Permission.objects.filter(
                content_type__model__in=("user", "group", "emailaddress")
            )
        )

    def test_delegated_identity_permissions_allow_inspection_only(self):
        self.client.force_login(self.staff)
        for obj in (self.superuser, self.group, self.address):
            prefix = f"admin:{obj._meta.app_label}_{obj._meta.model_name}"
            with self.subTest(model=prefix):
                row = reverse(f"{prefix}_change", args=[obj.pk])
                response = self.client.get(row)
                self.assertNotContains(response, 'name="_save"')
                if obj == self.superuser:
                    self.assertNotContains(response, self.superuser.password)
                self.assertEqual(self.client.post(row).status_code, 403)
                for action, args in (("add", ()), ("delete", (obj.pk,))):
                    url = reverse(f"{prefix}_{action}", args=args)
                    self.assertEqual(self.client.get(url).status_code, 403)
                    self.assertEqual(self.client.post(url).status_code, 403)

    def test_password_management_and_address_verification_require_superuser(self):
        password = reverse("admin:auth_user_password_change", args=[self.superuser.pk])
        addresses = reverse("admin:account_emailaddress_changelist")
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(password).status_code, 403)
        self.assertEqual(self.client.post(password).status_code, 403)
        self.assertNotContains(self.client.get(addresses), 'value="make_verified"')

        self.client.force_login(self.superuser)
        self.assertEqual(self.client.get(password).status_code, 200)
        self.assertContains(self.client.get(addresses), 'value="make_verified"')
        for obj in (self.staff, self.group, self.staff_address):
            prefix = f"admin:{obj._meta.app_label}_{obj._meta.model_name}"
            self.assertContains(
                self.client.get(reverse(f"{prefix}_change", args=[obj.pk])),
                'name="_save"',
            )

    def test_user_list_rejects_password_filters(self):
        self.client.force_login(self.staff)
        users = reverse("admin:accounts_user_changelist")
        self.assertContains(
            self.client.get(users, {"username": self.superuser.username}),
            self.superuser.username,
        )
        self.assertEqual(
            self.client.get(users, {"password": "synthetic"}).status_code, 400
        )

    @override_settings(PANDECT_REQUEST_ACTIVITY_ENABLED=True)
    def test_open_admin_session_requires_current_email_verification(self):
        case = Case.objects.create(owner=self.staff, name="Synthetic case")
        self.staff.user_permissions.add(Permission.objects.get(codename="view_case"))
        detail = reverse("admin:cases_case_change", args=[case.pk])
        self.client.force_login(self.staff)
        self.assertContains(self.client.get(detail), case.name)

        EmailAddress.objects.filter(user=self.staff).update(verified=False)
        for url in (detail, reverse("admin:index"), reverse("request_activity")):
            with self.subTest(url=url):
                response = self.client.get(url, follow=True)
                self.assertEqual(
                    response.redirect_chain[-1], (reverse("account_email"), 302)
                )
                self.assertNotContains(response, case.name)

        EmailAddress.objects.filter(user=self.staff).update(verified=True)
        self.assertContains(self.client.get(detail), case.name)
