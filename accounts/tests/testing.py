"""Synthetic verified identities for integration tests."""

from allauth.account.models import EmailAddress


def verify_test_email(user):
    if not user.email:
        user.email = f"{user.username}@example.test"
        user.save(update_fields=["email"])
    return EmailAddress.objects.create(
        user=user, email=user.email, verified=True, primary=True
    )
