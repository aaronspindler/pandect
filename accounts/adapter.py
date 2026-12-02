"""Control registration and resume case invitations after authentication."""

import logging
import re
from urllib.parse import urlsplit

from allauth.account.adapter import DefaultAccountAdapter
from django.conf import settings
from django.core.exceptions import ValidationError

logger = logging.getLogger("pandect.accounts")

INVITATION_COOKIE = "pandect_invitation"
INVITATION_COOKIE_AGE = 24 * 60 * 60


def _on_public_origin(url):
    origin = urlsplit(settings.PANDECT_PUBLIC_ORIGIN)
    return urlsplit(url)._replace(scheme=origin.scheme, netloc=origin.netloc).geturl()


class PandectAccountAdapter(DefaultAccountAdapter):
    def is_open_for_signup(self, request):
        return settings.PANDECT_ALLOW_SIGNUPS

    def pre_authenticate(self, request, **credentials):
        try:
            return super().pre_authenticate(request, **credentials)
        except ValidationError as error:
            if error.code == "too_many_login_attempts":
                logger.warning("event=authentication_rate_limited")
            raise

    def authentication_failed(self, request, **credentials):
        logger.warning("event=authentication_failed")
        return super().authentication_failed(request, **credentials)

    def pending_invitation(self, request):
        path = request.session.get("pending_invitation_path") or (
            request.get_signed_cookie(
                INVITATION_COOKIE, default="", max_age=INVITATION_COOKIE_AGE
            )
        )
        if isinstance(path, str) and re.fullmatch(
            r"/invitations/[A-Za-z0-9_-]{1,128}/", path
        ):
            return path
        return None

    def get_login_redirect_url(self, request):
        return self.pending_invitation(request) or super().get_login_redirect_url(
            request
        )

    def get_email_verification_redirect_url(self, email_address):
        return self.pending_invitation(
            self.request
        ) or super().get_email_verification_redirect_url(email_address)

    def get_reset_password_from_key_url(self, key):
        return _on_public_origin(super().get_reset_password_from_key_url(key))

    def get_email_confirmation_url(self, request, emailconfirmation):
        return _on_public_origin(
            super().get_email_confirmation_url(request, emailconfirmation)
        )
