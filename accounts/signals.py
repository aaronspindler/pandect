"""Record account security outcomes with UUIDs and fixed event names."""

import logging
from functools import partial
from uuid import UUID

from allauth.account import signals as allauth_signals
from django.contrib.auth.signals import user_logged_out
from django.db import transaction
from django.dispatch import receiver

logger = logging.getLogger("pandect.accounts")
ACCOUNT_EVENTS = {
    allauth_signals.user_logged_in: "login_succeeded",
    user_logged_out: "logout_requested",
    allauth_signals.user_signed_up: "account_registered",
    allauth_signals.password_set: "password_set",
    allauth_signals.password_changed: "password_changed",
    allauth_signals.password_reset: "password_reset",
    allauth_signals.email_changed: "primary_email_changed",
    allauth_signals.email_removed: "email_removed",
}


def _log_account_event(event, user_id):
    if isinstance(user_id, UUID):
        transaction.on_commit(
            partial(logger.info, "event=%s target=User/%s", event, user_id)
        )


@receiver(tuple(ACCOUNT_EVENTS))
def account_event(sender, signal, user, **kwargs):
    if user is not None:
        _log_account_event(ACCOUNT_EVENTS[signal], user.pk)


@receiver(allauth_signals.email_confirmed)
def email_confirmed(sender, email_address, **kwargs):
    _log_account_event("email_verified", email_address.user_id)
