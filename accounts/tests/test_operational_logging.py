from allauth.account.models import EmailAddress, EmailConfirmationHMAC
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse


class AccountOperationalLoggingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.password = "synthetic-password-Horse-758!"
        cls.user = get_user_model().objects.create_user(
            username="synthetic-private-username",
            email="synthetic-private@example.com",
            password=cls.password,
        )
        cls.email = EmailAddress.objects.create(
            user=cls.user, email=cls.user.email, primary=True, verified=True
        )

    def test_failed_login_successful_login_and_logout_log_only_safe_metadata(self):
        url = reverse("account_login")
        wrong_password = "synthetic-wrong-password"
        with (
            self.assertLogs("pandect.accounts") as records,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.assertEqual(
                self.client.post(
                    url, {"login": self.user.username, "password": wrong_password}
                ).status_code,
                200,
            )
            self.assertEqual(
                self.client.post(
                    url, {"login": self.user.email, "password": self.password}
                ).status_code,
                302,
            )
            self.assertEqual(
                self.client.post(reverse("account_logout")).status_code, 302
            )

        self.assertEqual(
            [record.getMessage() for record in records.records],
            [
                "event=authentication_failed",
                f"event=login_succeeded target=User/{self.user.pk}",
                f"event=logout_requested target=User/{self.user.pk}",
            ],
        )

    def test_email_verification_logs_account_uuid_without_email_or_key(self):
        self.email.verified = False
        self.email.save(update_fields=["verified"])
        key = EmailConfirmationHMAC(self.email).key
        with (
            self.assertLogs("pandect.accounts") as records,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.client.post(reverse("account_confirm_email", args=(key,)))

        self.email.refresh_from_db()
        self.assertTrue(self.email.verified)
        self.assertEqual(
            [record.getMessage() for record in records.records],
            [f"event=email_verified target=User/{self.user.pk}"],
        )
