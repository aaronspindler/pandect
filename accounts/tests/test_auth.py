import hashlib
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from allauth.account import app_settings as allauth_account_settings
from allauth.account.models import EmailAddress
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.core import mail
from django.core.cache.backends.db import DatabaseCache
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.tests.testing import verify_test_email
from cases.models import Case, CaseInvitation, CaseMembership


class AuthenticationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.password = "synthetic-correct-horse-742!"
        cls.user = get_user_model().objects.create_user(
            username="investigator",
            email="investigator@example.com",
            password=cls.password,
        )
        EmailAddress.objects.create(
            user=cls.user, email=cls.user.email, primary=True, verified=True
        )

    def test_user_password_is_hashed_and_custom_model_is_active(self):
        self.assertEqual(self.user._meta.label, "accounts.User")
        self.assertNotEqual(self.user.password, self.password)
        self.assertTrue(self.user.check_password(self.password))

    @override_settings(PANDECT_ALLOW_SIGNUPS=False)
    def test_verified_user_can_sign_in_with_email_when_signups_are_closed(self):
        response = self.client.post(
            reverse("account_login"),
            {"login": self.user.email, "password": self.password},
        )
        self.assertRedirects(response, reverse("cases:case_list"))
        self.assertEqual(self.client.session["_auth_user_id"], str(self.user.pk))
        self.assertEqual(
            self.client.get(reverse("account_email")).wsgi_request.user, self.user
        )

    def test_primary_verified_email_has_no_redundant_management_actions(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("account_email"))
        self.assertContains(response, self.user.email)
        self.assertContains(response, 'name="action_add"')
        for action in ("action_primary", "action_send", "action_remove"):
            self.assertNotContains(response, f'name="{action}"')

    @override_settings(
        PANDECT_PUBLIC_ORIGIN="https://pandect.example:8443",
        ALLOWED_HOSTS=["alternate.example"],
        SECURE_PROXY_SSL_HEADER=None,
    )
    def test_account_email_action_links_use_the_exact_configured_origin(self):
        self.client.force_login(self.user)
        secondary_email = "secondary@example.com"
        email_url = reverse("account_email")
        response = self.client.post(
            email_url,
            {"email": secondary_email, "action_add": ""},
            HTTP_HOST="alternate.example",
        )
        self.assertRedirects(response, email_url)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [secondary_email])
        self.assertRegex(
            mail.outbox[0].body,
            r"\bhttps://pandect\.example:8443/accounts/confirm-email/[^/\s]+/(?=\s|$)",
        )

        response = self.client.post(
            reverse("account_reset_password"),
            {"email": secondary_email},
            HTTP_HOST="alternate.example",
        )
        self.assertRedirects(response, reverse("account_reset_password_done"))
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(mail.outbox[1].to, [secondary_email])
        self.assertRegex(
            mail.outbox[1].body,
            r"\bhttps://pandect\.example:8443/accounts/password/reset/key/[^/\s]+/(?=\s|$)",
        )

    def test_secondary_email_controls_preserve_allauth_verification_and_actions(self):
        self.client.force_login(self.user)
        secondary = EmailAddress.objects.create(
            user=self.user, email="secondary@example.com"
        )
        url = reverse("account_email")
        response = self.client.get(url)
        for action in ("action_send", "action_remove"):
            self.assertContains(response, f'name="{action}"', count=1)
        self.assertNotContains(response, 'name="action_primary"')
        self.assertContains(response, "Remove secondary@example.com from your account?")
        self.client.post(url, {"email": secondary.email, "action_send": ""})
        self.assertEqual(mail.outbox[-1].to, [secondary.email])
        self.client.post(url, {"email": secondary.email, "action_primary": ""})
        secondary.refresh_from_db()
        self.assertFalse(secondary.primary)
        secondary.verified = True
        secondary.save(update_fields=["verified"])
        response = self.client.get(url)
        self.assertContains(response, 'name="action_primary"', count=1)
        self.assertNotContains(response, 'name="action_send"')
        self.client.post(url, {"email": secondary.email, "action_primary": ""})
        secondary.refresh_from_db()
        self.assertTrue(secondary.primary)
        self.client.post(url, {"email": self.user.email, "action_remove": ""})
        self.assertFalse(
            EmailAddress.objects.filter(user=self.user, email=self.user.email).exists()
        )
        self.assertTrue(EmailAddress.objects.filter(pk=secondary.pk).exists())

    def test_account_preferences_preserve_the_case_return_path(self):
        self.client.force_login(self.user)
        case = Case.objects.create(owner=self.user, name="Synthetic return context")
        case_url = reverse(
            "core:evidence:list", args=(case.pk,), query={"q": "Van", "page": 2}
        )
        email_url = reverse("account_email", query={"return_to": case_url})
        timezone_url = reverse("account_timezone", query={"return_to": case_url})
        password_url = reverse("account_change_password", query={"return_to": case_url})
        for url in (email_url, timezone_url, password_url):
            with self.subTest(url=url):
                self.assertContains(
                    self.client.get(url),
                    'href="' + case_url.replace("&", "&amp;") + '">Back to case',
                )
        self.assertRedirects(
            self.client.post(
                email_url, {"action_add": "", "email": "alias@example.com"}
            ),
            email_url,
        )
        self.assertRedirects(
            self.client.post(timezone_url, {"timezone": "America/Toronto"}),
            timezone_url,
        )
        self.assertRedirects(
            self.client.post(
                password_url,
                {
                    "oldpassword": self.password,
                    "password1": "synthetic-new-horse-313!",
                    "password2": "synthetic-new-horse-313!",
                    "next": case_url,
                },
            ),
            case_url,
            fetch_redirect_response=False,
        )

    def test_account_returns_to_the_filtered_case_directory(self):
        self.client.force_login(self.user)
        Case.objects.bulk_create(
            [
                Case(owner=self.user, name=f"Harbour synthetic case {number}")
                for number in range(26)
            ]
        )
        cases = reverse("cases:case_list")
        account = reverse("account_email")
        self.assertContains(
            self.client.get(cases),
            f'href="{account}" aria-label="Account · investigator"',
        )
        directory = reverse(
            "cases:case_list", query={"q": "Harbour", "ownership": "owned", "page": 2}
        )
        account_with_return = reverse("account_email", query={"return_to": directory})
        response = self.client.get(f"{directory}&unknown=omit-from-account-return")
        self.assertContains(
            response,
            f'href="{account_with_return}" aria-label="Account · investigator"',
        )
        self.assertNotContains(response, "omit-from-account-return")
        self.assertContains(
            self.client.get(account_with_return),
            f'href="{directory.replace("&", "&amp;")}">Back to all cases',
        )

    def test_password_setup_returns_to_case_for_account_without_a_password(self):
        self.user.set_unusable_password()
        self.user.save(update_fields=["password"])
        self.client.force_login(self.user)
        case = Case.objects.create(owner=self.user, name="Synthetic password setup")
        destination = reverse("core:analysis:index", args=(case.pk,))
        email_url = reverse("account_email", query={"return_to": destination})
        set_password = reverse("account_set_password", query={"return_to": destination})
        self.assertContains(self.client.get(email_url), f'href="{set_password}"')
        self.assertContains(
            self.client.get(set_password), f'name="next" value="{destination}"'
        )
        password = "synthetic-password-setup-472!"
        self.assertRedirects(
            self.client.post(
                set_password,
                {"password1": password, "password2": password, "next": destination},
            ),
            destination,
        )
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(password))

    def test_case_return_ignores_an_external_destination(self):
        self.client.force_login(self.user)
        self.assertNotContains(
            self.client.get(
                reverse("account_email"), {"return_to": "//other.example/cases/"}
            ),
            "Back to case",
        )

    def test_case_return_omits_unrecognized_origin_and_payload_parameters(self):
        self.client.force_login(self.user)
        case = Case.objects.create(owner=self.user, name="Synthetic query filtering")
        path = reverse("core:analysis:index", args=(case.pk,))
        unsafe_parameters = {
            "from_person": "forged-origin",
            "token": "secret-token",
            "next": "external.example",
        }
        response = self.client.get(path, unsafe_parameters)
        account_link = reverse("account_email", query={"return_to": path})
        self.assertContains(response, f'href="{account_link}"')
        for value in unsafe_parameters.values():
            self.assertNotContains(response, value)

    def test_reader_return_accepts_only_selectors_for_its_route(self):
        self.client.force_login(self.user)
        case_id, first, second = uuid4(), uuid4(), uuid4()
        params = {
            "message": str(first),
            "instance": str(second),
            "match": "2",
            "compare": f"{first},{second}",
            "sources_page": "3",
            "mode": "day",
            "document_page": "4",
            "passage": "10-19",
            "audio_interval": "0.5,1.0",
            "audio_attachment": str(second),
            "attachment_page": "2",
            "participant_id": str(first),
            "other_participant_id": str(second),
            "duplicate_row": str(first),
            "scan_page": "3",
            "results": "all",
            "result_page": "2",
            "sort": "value",
            "weak": "1",
            "evidence": str(first),
            "processing": "1",
            "sample_view": "omitted",
            "batch": str(second),
            "reviews": "messages",
            "outcome": "completed",
            "important": "1",
            "source_return": "opaque",
            "next": "//other.example",
        }
        for route, args, keys in (
            (
                "phone:conversation_detail",
                [case_id, first, second],
                ("message", "instance", "match", "compare", "weak"),
            ),
            ("core:analysis:browse", [case_id], ("sort", "weak", "evidence")),
            (
                "core:analysis:detail",
                [case_id, first],
                ("weak", "processing", "sample_view", "batch", "reviews", "outcome"),
            ),
            ("people:detail", [case_id, first], ("weak",)),
            ("core:evidence:packet", [case_id], ("important",)),
            ("geo:case_map", [case_id], ("mode",)),
            ("geo:trip_detail", [case_id, first], ("sources_page", "mode")),
            ("core:evidence:detail", [case_id, "document", first], ("document_page",)),
            ("core:evidence:detail", [case_id, "text", first], ("passage",)),
            (
                "core:evidence:detail",
                [case_id, "phone-call", first],
                ("audio_interval", "audio_attachment", "attachment_page"),
            ),
            ("core:evidence:detail", [case_id, "audio", first], ("audio_interval",)),
            (
                "core:analysis:report",
                [case_id, "calls"],
                ("participant_id", "other_participant_id"),
            ),
            ("core:analysis:report", [case_id, "vehicle-coverage"], ("duplicate_row",)),
            ("core:analysis:report", [case_id, "vehicle-speed"], ("duplicate_row",)),
            ("core:analysis:report", [case_id, "duplicates"], ()),
            (
                "socialmedia:sherlock_scan",
                [case_id, first, second],
                ("scan_page", "results", "result_page"),
            ),
            ("core:analysis:index", [case_id], ()),
        ):
            with self.subTest(route=route, args=args):
                destination = reverse(route, args=args, query=params)
                response = self.client.get(
                    reverse("account_email"), {"return_to": destination}
                )
                expected = reverse(
                    route, args=args, query={key: params[key] for key in keys}
                )
                self.assertEqual(response.context["account_return"], expected)
                malformed = reverse(
                    route, args=args, query={key: "not-a-selector" for key in keys}
                )
                response = self.client.get(
                    reverse("account_email"), {"return_to": malformed}
                )
                self.assertEqual(
                    response.context["account_return"], reverse(route, args=args)
                )

    def test_account_preserves_only_bounded_pagers_for_each_workspace(self):
        self.client.force_login(self.user)
        case_id, record = uuid4(), uuid4()
        for route, args, pager in (
            ("people:detail", (case_id, record), "account_page"),
            ("vehicle:detail", (case_id, record), "imports_page"),
            ("vehicle:delete", (case_id, record), "imports_page"),
            ("phone:instagram_start", (case_id,), "reviews"),
            ("phone:instagram_start", (case_id,), "completed"),
            ("cases:case_settings", (case_id,), "invitations_page"),
            ("core:analysis:processing", (case_id,), "batches_page"),
            ("core:analysis:processing", (case_id,), "imports_page"),
            ("core:analysis:processing", (case_id,), "sherlock_page"),
            ("core:analysis:processing", (case_id,), "queued_sherlock_page"),
            ("core:analysis:processing", (case_id,), "running_sherlock_page"),
            ("core:analysis:processing", (case_id,), "address_reviews_page"),
            ("core:analysis:processing", (case_id,), "address_failures_page"),
            ("socialmedia:sherlock_scans", (case_id, record), "scan_page"),
            ("core:analysis:report", (case_id, "calls"), "pair_page"),
            ("core:evidence:chronology", (case_id,), "originals_page"),
            ("core:evidence:detail", (case_id, "text-message", record), "thread_page"),
            ("core:analysis:detail", (case_id, record), "layout_page"),
            ("core:analysis:detail", (case_id, record), "writer_page"),
            ("core:analysis:detail", (case_id, record), "sample_page"),
            ("core:analysis:detail", (case_id, record), "excluded_page"),
            ("core:analysis:detail", (case_id, record), "ruled_out_page"),
            ("people:writing_style", (case_id, record), "writing_page"),
        ):
            with self.subTest(route=route, pager=pager):
                for value in ("3", "-1", "１２", "1234567890", "opaque"):
                    origin = reverse(
                        route,
                        args=args,
                        query={
                            pager: value,
                            "unknown_page": "2",
                            "page": "invalid",
                            "token": "opaque",
                        },
                    )
                    expected = reverse(
                        route, args=args, query={pager: value} if value == "3" else {}
                    )
                    response = self.client.get(
                        reverse("account_email"), {"return_to": origin}
                    )
                    self.assertEqual(response.context["account_return"], expected)

    def test_account_preserves_processing_review_and_batch_selections(self):
        self.client.force_login(self.user)
        case_id, batch_id = uuid4(), uuid4()
        for selector, value in (
            ("reviews", "messages"),
            ("imports", "review"),
            ("batch", str(batch_id)),
        ):
            with self.subTest(selector=selector):
                processing = reverse(
                    "core:analysis:processing",
                    args=[case_id],
                    query={selector: value},
                    fragment="processing-history",
                )
                account = reverse("account_email", query={"return_to": processing})
                self.assertEqual(
                    self.client.get(account).context["account_return"], processing
                )
                for route, selection in (
                    ("core:analysis:processing", "invalid"),
                    ("core:analysis:index", value),
                ):
                    path = reverse(route, args=[case_id])
                    response = self.client.get(
                        reverse("account_email"),
                        {"return_to": f"{path}?{selector}={selection}"},
                    )
                    self.assertEqual(response.context["account_return"], path)

    def test_wrong_account_invitee_can_switch_accounts_and_resume(self):
        self.client.force_login(self.user)
        invitee = get_user_model().objects.create_user(
            username="invited-colleague",
            email="invited-colleague@example.com",
            password=self.password,
        )
        EmailAddress.objects.create(
            user=invitee, email=invitee.email, verified=True, primary=True
        )
        case = Case.objects.create(owner=self.user, name="Synthetic account switch")
        token = "synthetic-account-switch"
        CaseInvitation.objects.create(
            case=case,
            email=invitee.email,
            invited_by=self.user,
            token_digest=hashlib.sha256(token.encode()).hexdigest(),
            expires_at=timezone.now() + timedelta(days=1),
        )
        invitation = reverse("invitation_accept", args=(token,))
        wrong_account = self.client.get(invitation)
        logout = reverse("account_logout", query={"next": invitation})
        self.assertContains(wrong_account, logout, status_code=403)
        self.assertContains(self.client.get(logout), "Switch accounts")
        response = self.client.post(
            reverse("account_logout"), {"next": invitation}, follow=True
        )
        self.assertEqual(response.redirect_chain[-1], (reverse("account_login"), 302))
        self.assertRedirects(
            self.client.post(
                reverse("account_login"),
                {"login": invitee.email, "password": self.password},
            ),
            invitation,
        )
        self.assertContains(self.client.get(invitation), "Accept invitation")
        self.assertFalse(
            CaseMembership.objects.filter(case=case, user=invitee).exists()
        )

    def test_incorrect_password_does_not_create_session(self):
        response = self.client.post(
            reverse("account_login"),
            {"login": self.user.username, "password": "incorrect-password"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_unverified_user_must_confirm_email_before_signing_in(self):
        EmailAddress.objects.filter(user=self.user).update(verified=False)
        response = self.client.post(
            reverse("account_login"),
            {"login": self.user.username, "password": self.password},
        )
        self.assertRedirects(response, reverse("account_email_verification_sent"))
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertEqual(mail.outbox[0].to, [self.user.email])

    @override_settings(PANDECT_ALLOW_SIGNUPS=True)
    def test_signup_creates_custom_user_and_requires_email_verification(self):
        login = self.client.get(reverse("account_login"))
        self.assertContains(login, f'href="{reverse("account_signup")}"')
        response = self.client.post(
            reverse("account_signup"),
            {
                "username": "new-investigator",
                "email": "new@example.com",
                "password1": self.password,
                "password2": self.password,
            },
        )
        self.assertRedirects(response, reverse("account_email_verification_sent"))
        user = get_user_model().objects.get(username="new-investigator")
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertFalse(EmailAddress.objects.get(user=user).verified)
        self.assertEqual(mail.outbox[0].to, ["new@example.com"])

    @override_settings(PANDECT_ALLOW_SIGNUPS=False)
    def test_closed_registration_blocks_get_and_post_even_with_pending_invitation(self):
        session = self.client.session
        session["pending_invitation_path"] = "/invitations/synthetic-token/"
        session.save()
        before = get_user_model().objects.count()
        for method in ("get", "post"):
            with self.subTest(method=method):
                response = getattr(self.client, method)(
                    reverse("account_signup"),
                    {
                        "username": "closed-investigator",
                        "email": "closed@example.com",
                        "password1": self.password,
                        "password2": self.password,
                    },
                )
                self.assertContains(response, "Registration is closed")
                self.assertNotContains(response, "<form")
                self.assertNotContains(response, f'href="{reverse("account_signup")}"')
                self.assertEqual(get_user_model().objects.count(), before)
                self.assertNotIn("_auth_user_id", self.client.session)
        self.assertEqual(mail.outbox, [])

    @override_settings(PANDECT_ALLOW_SIGNUPS=False)
    def test_closed_registration_login_explains_availability_without_signup_links(self):
        response = self.client.get(reverse("account_login"))
        self.assertContains(response, "Account registration is currently closed")
        self.assertNotContains(response, f'href="{reverse("account_signup")}"')
        self.assertContains(response, 'name="login"')
        self.assertContains(response, 'type="submit"')

    @override_settings(PANDECT_ALLOW_SIGNUPS=False)
    def test_existing_invitee_can_sign_in_and_accept_when_signups_are_closed(self):
        owner = get_user_model().objects.create_user(
            username="case-owner", email="case-owner@example.com"
        )
        case = Case.objects.create(owner=owner, name="Synthetic invited case")
        token = "synthetic-invitation-token"
        invitation = CaseInvitation.objects.create(
            case=case,
            email=self.user.email,
            invited_by=owner,
            token_digest=hashlib.sha256(token.encode()).hexdigest(),
            expires_at=timezone.now() + timedelta(days=1),
        )
        invitation_url = reverse("invitation_accept", args=(token,))
        before = Session.objects.count()
        response = self.client.get(invitation_url)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Session.objects.count(), before)
        response = self.client.post(
            reverse("account_login"),
            {"login": self.user.email, "password": self.password},
        )
        self.assertRedirects(response, invitation_url)
        self.assertFalse(
            CaseMembership.objects.filter(case=case, user=self.user).exists()
        )
        response = self.client.post(invitation_url)
        self.assertRedirects(response, reverse("core:analysis:index", args=(case.pk,)))
        self.assertTrue(
            CaseMembership.objects.filter(case=case, user=self.user).exists()
        )
        invitation.refresh_from_db()
        self.assertEqual(invitation.accepted_by, self.user)

    def test_invalid_invitation_does_not_allocate_continuation_state(self):
        before = Session.objects.count()
        for token in ("invalid!format", "unknown-valid-format"):
            with self.subTest(token=token):
                response = self.client.get(reverse("invitation_accept", args=(token,)))
                self.assertEqual(response.status_code, 404)
                self.assertNotIn(settings.SESSION_COOKIE_NAME, response.cookies)
                self.assertNotIn("pandect_invitation", response.cookies)
        self.assertEqual(Session.objects.count(), before)

    def test_login_requires_csrf_token(self):
        client = Client(enforce_csrf_checks=True)
        response = client.post(
            reverse("account_login"),
            {"login": self.user.username, "password": self.password},
        )
        self.assertEqual(response.status_code, 403)
        self.assertNotIn("_auth_user_id", client.session)

    def test_logout_requires_post(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse("account_logout")).status_code, 200)
        self.assertIn("_auth_user_id", self.client.session)
        self.client.post(reverse("account_logout"))
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_admin_requires_staff_access(self):
        response = self.client.get(reverse("admin:index"))
        self.assertRedirects(
            response,
            f"{reverse('admin:login')}?next={reverse('admin:index')}",
            fetch_redirect_response=False,
        )
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse("admin:index")).status_code, 302)

    def test_admin_login_uses_allauth_instead_of_accepting_credentials(self):
        operator = get_user_model().objects.create_superuser(
            username="login-operator",
            email="login-operator@example.test",
            password=self.password,
        )
        target = reverse("admin:index")
        expected = f"{reverse('account_login')}?next={target}"
        url = f"{reverse('admin:login')}?next={target}"
        self.assertRedirects(self.client.get(url), expected)
        response = self.client.post(
            url, {"username": operator.username, "password": self.password}
        )
        self.assertRedirects(response, expected)
        self.assertNotIn("_auth_user_id", self.client.session)

        response = self.client.post(
            expected, {"login": operator.username, "password": self.password}
        )
        self.assertRedirects(response, reverse("account_email_verification_sent"))
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_configured_custom_actions_preserve_authentication_limits(self):
        limits = allauth_account_settings.RATE_LIMITS
        for action in (
            "login",
            "login_failed",
            "signup",
            "reset_password",
            "reset_password_from_key",
            "confirm_email",
            "manage_email",
            "change_password",
            "reauthenticate",
            "assemblyline_review",
            "imessage_row_review",
            "screenshot_import",
            "invitation_open",
        ):
            with self.subTest(action=action):
                self.assertTrue(limits.get(action))

    @override_settings(ACCOUNT_RATE_LIMITS={"login": "2/m/ip"})
    def test_login_limit_is_shared_by_independent_database_cache_instances(self):
        configuration = settings.CACHES["default"]
        first_cache = DatabaseCache(configuration["LOCATION"], configuration)
        second_cache = DatabaseCache(configuration["LOCATION"], configuration)
        data = {"login": self.user.username, "password": "incorrect"}
        for backend, expected in (
            (first_cache, 200),
            (second_cache, 200),
            (first_cache, 429),
        ):
            with patch("allauth.core.internal.ratelimit.cache", backend):
                response = Client().post(
                    reverse("account_login"), data, REMOTE_ADDR="192.0.2.101"
                )
            self.assertEqual(response.status_code, expected)
        with patch("allauth.core.internal.ratelimit.cache", second_cache):
            response = Client().post(
                reverse("account_login"), data, REMOTE_ADDR="192.0.2.102"
            )
        self.assertEqual(response.status_code, 200)

    def test_superuser_can_access_admin(self):
        superuser = get_user_model().objects.create_superuser(
            username="operator", email="operator@example.com", password=self.password
        )
        verify_test_email(superuser)
        self.client.force_login(superuser)
        self.assertEqual(self.client.get(reverse("admin:index")).status_code, 200)
