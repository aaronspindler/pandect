import hashlib
import logging
from datetime import timedelta
from unittest.mock import patch

from allauth.account.models import EmailAddress
from django.conf import settings
from django.contrib.auth import get_user_model
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone
from gunicorn.config import Config

from accounts.adapter import INVITATION_COOKIE, PandectAccountAdapter
from cases.models import Case, CaseInvitation, CaseMembership
from config.privacy import (
    PrivateAccessLogger,
    PrivateLogFilter,
    PrivatePageMiddleware,
    redact_url,
)


class ProductAccessTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="product-access", email="access@example.com", password="synthetic"
        )

    def invitation_path(self):
        owner = get_user_model().objects.create_user(username="inviting-owner")
        case = Case.objects.create(owner=owner, name="Private synthetic case")
        token = "synthetic-invitation-token"
        CaseInvitation.objects.create(
            case=case,
            email=self.user.email,
            invited_by=owner,
            token_digest=hashlib.sha256(token.encode()).hexdigest(),
            expires_at=timezone.now() + timedelta(days=1),
        )
        return reverse("invitation_accept", args=(token,))

    def test_anonymous_html_and_enhanced_requests_require_authentication(self):
        self.assertRedirects(
            self.client.get(reverse("cases:case_list")),
            reverse("account_login") + "?next=/cases/",
        )
        response = self.client.get(
            reverse("cases:case_list"), HTTP_ACCEPT="application/json"
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["code"], "authentication_required")
        response = self.client.get(
            reverse("cases:case_list"), HTTP_ACCEPT="text/html, application/json;q=0"
        )
        self.assertRedirects(response, reverse("account_login") + "?next=/cases/")

    def test_forced_unverified_session_cannot_open_case_material(self):
        case = Case.objects.create(owner=self.user, name="Private synthetic case")
        self.client.force_login(self.user)
        response = self.client.get(reverse("cases:case_detail", args=(case.pk,)))
        self.assertRedirects(response, reverse("account_email"))
        response = self.client.get(
            reverse("cases:case_detail", args=(case.pk,)),
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(response.status_code, 403)
        self.assertNotContains(response, case.name, status_code=403)
        self.assertEqual(response.json()["code"], "verification_required")

    def test_verified_login_leads_to_cases_and_home_remains_public(self):
        EmailAddress.objects.create(
            user=self.user, email=self.user.email, verified=True, primary=True
        )
        response = self.client.post(
            reverse("account_login"),
            {"login": self.user.email, "password": "synthetic"},
        )
        case_list = reverse("cases:case_list")
        self.assertRedirects(response, case_list, fetch_redirect_response=False)
        response = self.client.get(case_list)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["X-Robots-Tag"], "noindex")
        self.assertEqual(self.client.get(reverse("marketing:home")).status_code, 200)

    def test_workspace_routes_send_noindex_to_anonymous_crawlers(self):
        for path, status in (
            (reverse("account_login"), 200),
            (reverse("cases:case_list"), 302),
            (reverse("invitation_accept", args=("synthetic-token",)), 404),
            (reverse("admin:index"), 302),
        ):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, status)
                self.assertEqual(response["X-Robots-Tag"], "noindex")

    def test_unverified_session_keeps_invitation_through_confirmation(self):
        self.client.force_login(self.user)
        invitation_path = self.invitation_path()
        self.assertRedirects(self.client.get(invitation_path), reverse("account_email"))
        self.assertEqual(
            self.client.session["pending_invitation_path"], invitation_path
        )
        request = RequestFactory().get("/accounts/confirm-email/synthetic/")
        request.session = self.client.session
        adapter = PandectAccountAdapter()
        adapter.request = request
        self.assertEqual(
            adapter.get_email_verification_redirect_url(None), invitation_path
        )
        self.assertEqual(adapter.get_login_redirect_url(request), invitation_path)
        request.session["pending_invitation_path"] = "https://untrusted.example/"
        self.assertIsNone(adapter.pending_invitation(request))

    def test_anonymous_invitation_survives_the_sign_in_flow(self):
        path = self.invitation_path()
        response = self.client.get(path)
        self.assertRedirects(response, reverse("account_login"))
        self.assertNotIn(settings.SESSION_COOKIE_NAME, response.cookies)
        self.assertTrue(response.cookies[INVITATION_COOKIE]["httponly"])
        EmailAddress.objects.create(
            user=self.user, email=self.user.email, verified=True, primary=True
        )
        response = self.client.post(
            reverse("account_login"),
            {"login": self.user.email, "password": "synthetic"},
        )
        self.assertRedirects(response, path, fetch_redirect_response=False)

    def test_wrong_verified_email_keeps_invitation_for_alias_verification(self):
        owner = get_user_model().objects.create_user(username="inviting-owner")
        case = Case.objects.create(owner=owner, name="Private alias invitation")
        token = "synthetic-alias-token"
        CaseInvitation.objects.create(
            case=case,
            email="invited-alias@example.com",
            invited_by=owner,
            token_digest=hashlib.sha256(token.encode()).hexdigest(),
            expires_at=timezone.now() + timedelta(days=1),
        )
        EmailAddress.objects.create(
            user=self.user, email=self.user.email, verified=True, primary=True
        )
        self.client.force_login(self.user)
        path = reverse("invitation_accept", args=(token,))
        response = self.client.get(path)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.client.session["pending_invitation_path"], path)
        self.assertNotContains(response, case.name, status_code=403)
        EmailAddress.objects.create(
            user=self.user, email="invited-alias@example.com", verified=True
        )
        self.assertContains(self.client.get(path), "Accept invitation")
        self.assertNotIn("pending_invitation_path", self.client.session)

    def test_private_pages_have_no_store_and_same_origin_referrers(self):
        for path in (
            "/cases/",
            "/accounts/",
            "/invitations/synthetic-token/",
            "/admin/",
        ):
            for prefix in ("", "/pandect"):
                with self.subTest(path=path, prefix=prefix):
                    request = RequestFactory().get(path, SCRIPT_NAME=prefix)
                    response = PrivatePageMiddleware(
                        lambda request: HttpResponse("Synthetic")
                    )(request)
                    self.assertIn("no-store", response["Cache-Control"])
                    self.assertIn("private", response["Cache-Control"])
                    self.assertEqual(response["Referrer-Policy"], "same-origin")
                    self.assertEqual(response["X-Robots-Tag"], "noindex")

    def test_private_page_markers_change_when_the_same_user_signs_in_again(self):
        EmailAddress.objects.create(
            user=self.user, email=self.user.email, verified=True
        )
        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        self.client.force_login(self.user)
        page = self.client.get(reverse("cases:case_list"))
        marker = page["X-Pandect-Session"]
        self.assertContains(page, f'data-session="{marker}"')
        self.assertNotContains(page, self.client.session.session_key)
        admin = self.client.get(reverse("admin:index"))
        self.assertIn("no-store", admin["Cache-Control"])
        admin_marker = admin["X-Pandect-Session"]
        self.assertContains(admin, f'data-session="{admin_marker}"')
        unrelated_owner = get_user_model().objects.create_user(username="other-owner")
        case = Case.objects.create(owner=unrelated_owner, name="Synthetic shared case")
        CaseMembership.objects.create(case=case, user=self.user, role="viewer")
        next_admin = self.client.get(reverse("admin:index"))
        self.assertNotEqual(admin_marker, next_admin["X-Pandect-Session"])
        self.assertEqual(
            marker, self.client.get(reverse("cases:case_list"))["X-Pandect-Session"]
        )
        self.client.logout()
        self.assertNotIn("X-Pandect-Session", self.client.get(reverse("account_login")))
        self.client.force_login(self.user)
        self.assertNotEqual(
            marker, self.client.get(reverse("cases:case_list"))["X-Pandect-Session"]
        )

    def test_session_checks_keep_the_page_gate_and_return_only_the_marker(self):
        headers = {"Accept": "application/json"}
        product = reverse("product_session_check")
        account = reverse("account_session_check")
        admin = reverse("admin_session_check")
        self.assertEqual(self.client.get(account).status_code, 401)
        self.assertEqual(self.client.get(product, headers=headers).status_code, 401)
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(product, headers=headers).status_code, 403)
        self.assertEqual(self.client.get(admin).status_code, 302)
        self.assertEqual(self.client.get(account).status_code, 204)
        EmailAddress.objects.create(
            user=self.user, email=self.user.email, verified=True
        )
        self.user.is_staff = True
        self.user.save(update_fields=["is_staff"])
        for route, check in (
            ("cases:case_list", product),
            ("account_email", account),
            ("admin:index", admin),
        ):
            with self.subTest(route=route):
                page = self.client.get(reverse(route))
                self.assertContains(page, f'data-session-url="{check}"')
                response = self.client.get(check, headers=headers)
                self.assertEqual(response.status_code, 204)
                self.assertFalse(response.content)
                self.assertEqual(
                    response["X-Pandect-Session"], page["X-Pandect-Session"]
                )
                self.assertIn("no-store", response["Cache-Control"])


class PrivateLoggingTests(SimpleTestCase):
    def test_gunicorn_protocol_errors_log_safe_exception_metadata(self):
        with patch("gunicorn.glogging.logging.getLogger", side_effect=logging.Logger):
            logger = PrivateAccessLogger(Config())
        target = "/invitations/synthetic-key/?q=synthetic-search"
        with self.assertLogs(logger.error_log) as captured:
            try:
                raise ValueError(target)
            except ValueError:
                logger.exception("Error handling request %s", target)
        self.assertIn(
            "event=web_server_error exception_type=ValueError", captured.output[0]
        )
        self.assertNotIn("/invitations/", captured.output[0])
        self.assertNotIn("synthetic-key", captured.output[0])
        self.assertNotIn("synthetic-search", captured.output[0])

    def test_development_server_logs_only_status(self):
        record = logging.LogRecord(
            "django.server",
            logging.WARNING,
            "synthetic.py",
            1,
            '"GET %s HTTP/1.1" 403',
            ("/invitations/synthetic-secret/?q=sensitive-source",),
            None,
        )
        record.status_code = 403
        self.assertTrue(PrivateLogFilter().filter(record))
        self.assertNotIn("synthetic-secret", record.getMessage())
        self.assertNotIn("sensitive-source", record.getMessage())
        self.assertEqual(record.getMessage(), "event=development_server status=403")
        self.assertEqual(redact_url("/cases/?q=source%20claim&page=2"), "/cases/")

    def test_account_credential_paths_are_redacted(self):
        for route in ("/accounts/confirm-email/", "/accounts/password/reset/key/"):
            with self.subTest(route=route):
                self.assertEqual(
                    redact_url(f"GET {route}synthetic-key/ HTTP/1.1"),
                    f"GET {route}[redacted]/ HTTP/1.1",
                )

    def test_encoded_private_path_is_redacted_without_decoding_log_content(self):
        self.assertEqual(
            redact_url("GET /%61ccounts/confirm-email/synthetic%3Asecret/ HTTP/1.1"),
            "[redacted]",
        )
        self.assertEqual(
            redact_url("/%61ccounts/password/reset/key/fakeuid-synthetic/?q=private"),
            "[redacted]",
        )
        self.assertEqual(
            redact_url("/cases/synthetic%20slug/"), "/cases/synthetic%20slug/"
        )
