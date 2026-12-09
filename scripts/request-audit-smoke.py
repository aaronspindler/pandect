"""Read Gunicorn audit history and private bodies across web container replacement."""

import hashlib
import http.client
import os
import sys
import time
from urllib.parse import urlencode
from uuid import UUID, uuid4

import django
from django.conf import settings


def session(account):
    from django.test import Client

    client = Client()
    client.force_login(account)
    name = settings.SESSION_COOKIE_NAME
    return f"{name}={client.cookies[name].value}"


def account(name, *, superuser=False):
    from allauth.account.models import EmailAddress
    from django.contrib.auth import get_user_model

    username = f"{name}-{uuid4().hex}"
    user = get_user_model().objects.create_user(
        username=username,
        email=f"{username}@example.test",
        is_superuser=superuser,
        is_staff=superuser,
    )
    EmailAddress.objects.create(
        user=user, email=user.email, primary=True, verified=True
    )
    return user


def request(path, *, data=None, headers=None, streaming=False, reuse=None):
    conn = reuse or http.client.HTTPConnection("127.0.0.1", 8000, timeout=10)
    try:
        conn.request(
            "GET" if data is None else "POST",
            path,
            body=data,
            headers={"Host": "localhost", **(headers or {})},
        )
        with conn.getresponse() as response:
            return response.status, response.read(1 if streaming else None)
    finally:
        if reuse is None:
            conn.close()


def csrf_headers(cookie):
    csrf = "s" * 32
    return {
        "Cookie": cookie + f"; {settings.CSRF_COOKIE_NAME}={csrf}",
        "X-CSRFToken": csrf,
        "Content-Type": "application/x-www-form-urlencoded",
    }


def capture():
    from cases.models import Case

    owner = account("audit-member")
    cookie = session(owner)
    case = Case.objects.create(owner=owner, name="Request capture smoke")
    body = urlencode(
        {
            "name": "Revised synthetic case",
            "expected_updated_at": case.updated_at.isoformat(),
        }
    ).encode("ascii")
    agent = f"SyntheticAuditBrowser/{case.pk}"
    anonymous_path = f"/trust/?fixture={case.pk}"
    conn = http.client.HTTPConnection("127.0.0.1", 8000, timeout=10)
    try:
        status, _ = request(
            f"/cases/{case.pk}/settings/",
            data=body,
            headers={
                **csrf_headers(cookie),
                "X-Audit-Fixture": "original-header",
                "User-Agent": agent,
            },
            reuse=conn,
        )
        assert status == 302, status
        peer = conn.sock
        assert (
            request(anonymous_path, headers={"User-Agent": agent}, reuse=conn)[0] == 200
        )
        assert peer is not None and conn.sock is peer
    finally:
        conn.close()
    status, prefix = request(
        f"/events/cases/{case.pk}/", headers={"Cookie": cookie}, streaming=True
    )
    assert (status, prefix) == (200, b":")
    # Only synthetic identifiers and a content digest cross the container boundary.
    print(f"{case.pk}:{hashlib.sha256(body).hexdigest()}")


def verify(receipt):
    from django.db import connection

    from cases.models import Case
    from request_activity.bodies import open_body
    from request_activity.store import Reader

    case_id, expected_digest = receipt.split(":")
    case = Case.objects.get(pk=UUID(case_id))
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        with Reader() as reader:
            rows = [
                reader.get(r.event_id)
                for r in reader.lookup(account_id=case.owner_id).rows
            ]
            forms = [r for r in rows if r.method == "POST"]
            streams = [
                r for r in rows if r.details.get("path") == f"/events/cases/{case_id}/"
            ]
            if len(forms) == len(streams) == 1:
                form, stream = forms[0], streams[0]
                if (
                    form.details.get("body", {}).get("state") == "complete"
                    and stream.status == 200
                ):
                    break
        time.sleep(0.2)
    else:
        raise AssertionError(
            "The replacement web container could not read completed request records."
        )
    with Reader() as reader:
        linked = [
            reader.get(r.event_id)
            for r in reader.lookup(fingerprint=form.fingerprint).rows
        ]
    assert any(
        r.account_id is None
        and r.details.get("query") == f"fixture={case_id}"
        and r.details.get("authentication") == "anonymous"
        for r in linked
    )
    assert ["x-audit-fixture", "original-header"] in [
        [k.lower(), v] for k, v in form.details["headers"]
    ]
    cookie_value = next(v for k, v in form.details["headers"] if k.lower() == "cookie")
    assert f"{settings.SESSION_COOKIE_NAME}=hmac-" in cookie_value
    with open_body(form.event_id) as saved:
        assert hashlib.file_digest(saved, "sha256").hexdigest() == expected_digest
    detail = f"/admin/request-activity/{form.event_id}/"
    assert request(detail, headers={"Cookie": session(case.owner)})[0] in (302, 403)
    reviewer = session(account("audit-reviewer", superuser=True))
    case.delete()
    assert (
        request(
            f"/admin/request-activity/{stream.event_id}/", headers={"Cookie": reviewer}
        )[0]
        == 200
    )
    status, body = request(detail + "body/", headers={"Cookie": reviewer})
    assert status == 200 and hashlib.sha256(body).hexdigest() == expected_digest
    assert (
        request(
            detail + "delete/",
            data=urlencode({"confirm": str(form.event_id)}),
            headers=csrf_headers(reviewer),
        )[0]
        == 302
    )
    assert request(detail + "body/", headers={"Cookie": reviewer})[0] == 404
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT body_pending FROM request_activity.deletions WHERE event_id=%s",
            (form.event_id,),
        )
        assert cursor.fetchone() == (False,)
    print(
        "PostgreSQL history, session attribution, stream disconnect and private bodies "
        "survived web container replacement: OK"
    )


if __name__ == "__main__":
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    django.setup()
    if settings.DATABASES["default"]["NAME"] != "pandect_smoke":
        raise RuntimeError("This probe requires the disposable Compose smoke database.")
    if sys.argv[1:] == ["capture"]:
        capture()
    elif len(sys.argv) == 3 and sys.argv[1] == "verify":
        verify(sys.argv[2])
    else:
        raise SystemExit("Choose capture or verify with the synthetic capture receipt.")
