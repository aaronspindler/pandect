"""Exercise the actual Gunicorn audit producer and ingester on a disposable database."""

import http.client
import os
import secrets
import socket
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlencode
from uuid import uuid4

import django
import psycopg
from django.conf import settings
from django.core.management import call_command
from psycopg import sql
from psycopg.conninfo import make_conninfo


def stop(process):
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def provision():
    # Only the isolated Compose smoke or local synthetic verification cluster.
    db = settings.DATABASES["default"]
    if (db["NAME"], db["USER"]) not in {
        ("pandect_smoke", "pandect_smoke"),
        ("pandect_audit_project", "audit_test"),
    }:
        raise RuntimeError("This probe requires the disposable smoke database.")
    suffix = uuid4().hex[:12]
    database = f"test_request_activity_{suffix}"
    connection = dict(
        host=db["HOST"], port=db["PORT"], user=db["USER"], password=db["PASSWORD"]
    )
    with psycopg.connect(**connection, dbname=db["NAME"], autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
    roles = {}
    admin_dsn = make_conninfo(**connection, dbname=database)
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        for name in ("reader", "writer", "deletion"):
            role = f"audit_{name}_{suffix}"
            password = secrets.token_urlsafe(32)
            conn.execute(
                sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(role), sql.Literal(password)
                )
            )
            roles[name] = role
            os.environ[f"PANDECT_REQUEST_ACTIVITY_{name.upper()}_DSN"] = make_conninfo(
                host=db["HOST"],
                port=db["PORT"],
                dbname=database,
                user=role,
                password=password,
            )
    os.environ["PANDECT_REQUEST_ACTIVITY_MIGRATION_DSN"] = admin_dsn
    call_command("request_activity", "init", verbosity=0)
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        for role in roles.values():
            conn.execute(
                sql.SQL("GRANT USAGE ON SCHEMA request_activity TO {}").format(
                    sql.Identifier(role)
                )
            )
        for name, grants in {
            "reader": (
                "SELECT ON request_activity.events, request_activity.capture_gaps",
            ),
            "writer": (
                "INSERT ON request_activity.events",
                "SELECT(event_id) ON request_activity.deletions",
                "INSERT, SELECT(started_at,last_at), UPDATE(last_at) "
                "ON request_activity.capture_gaps",
            ),
            "deletion": (
                "DELETE, SELECT(event_id,body_stored) ON request_activity.events",
                "INSERT, SELECT, UPDATE(body_pending) ON request_activity.deletions",
            ),
        }.items():
            for grant in grants:
                conn.execute(
                    sql.SQL("GRANT " + grant + " TO {}").format(
                        sql.Identifier(roles[name])
                    )
                )
    os.environ.pop("PANDECT_REQUEST_ACTIVITY_MIGRATION_DSN")


def main():
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    django.setup()
    from allauth.account.models import EmailAddress
    from django.contrib.auth import get_user_model
    from django.test import Client

    from cases.models import Case
    from request_activity.store import Reader

    provision()
    with ExitStack() as stack:
        root = Path(
            stack.enter_context(TemporaryDirectory(prefix="pandect-audit-smoke-"))
        )
        bodies = root / "bodies"
        bodies.mkdir(mode=0o700)
        os.environ.update(
            PANDECT_REQUEST_ACTIVITY_ENABLED="true",
            PANDECT_REQUEST_ACTIVITY_SPOOL=str(root / "spool.sqlite"),
            PANDECT_REQUEST_ACTIVITY_BODY_DIR=str(bodies),
            PANDECT_REQUEST_ACTIVITY_KEY=secrets.token_urlsafe(42),
            PANDECT_REQUEST_ACTIVITY_TRUSTED_PROXIES="",
        )

        def session(name, *, superuser=False):
            username = f"{name}-{uuid4().hex}"
            account = get_user_model().objects.create_user(
                username=username,
                email=f"{username}@example.test",
                is_superuser=superuser,
                is_staff=superuser,
            )
            EmailAddress.objects.create(
                user=account, email=account.email, primary=True, verified=True
            )
            client = Client()
            client.force_login(account)
            return (
                account,
                f"{settings.SESSION_COOKIE_NAME}={client.cookies[settings.SESSION_COOKIE_NAME].value}",
            )

        owner, owner_cookie = session("audit-member")
        _, reviewer_cookie = session("audit-reviewer", superuser=True)
        case = Case.objects.create(owner=owner, name="Request capture smoke")
        case_path = f"/events/cases/{case.pk}/"
        with socket.socket() as reserve:
            reserve.bind(("127.0.0.1", 0))
            port = reserve.getsockname()[1]
        for args in (
            [sys.executable, "manage.py", "request_activity", "ingest"],
            [
                sys.executable,
                "-m",
                "gunicorn",
                "--config",
                "config/gunicorn.py",
                "--no-control-socket",
                "--bind",
                f"127.0.0.1:{port}",
                "config.asgi:application",
            ],
        ):
            proc = subprocess.Popen(args)
            stack.callback(stop, proc)

        def request(
            path, *, method="GET", headers=None, data=None, streaming=False, reuse=None
        ):
            conn = reuse or http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request(
                    method,
                    path,
                    body=data,
                    headers={"Host": "localhost", **(headers or {})},
                )
                response = conn.getresponse()
                try:
                    return response.status, response.read(1 if streaming else None)
                finally:
                    response.close()
            finally:
                if reuse is None:
                    conn.close()

        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                if request("/events/health/")[0] == 200:
                    break
            except OSError:
                pass
            time.sleep(0.2)
        else:
            raise RuntimeError("Audit smoke ASGI server did not become healthy.")

        csrf = "s" * 32
        user_agent = "SyntheticAuditBrowser/1.0"
        raw = urlencode(
            {
                "name": "Revised synthetic case",
                "expected_updated_at": case.updated_at.isoformat(),
            }
        ).encode("ascii")
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            status, _ = request(
                f"/cases/{case.pk}/settings/",
                method="POST",
                data=raw,
                headers={
                    "Cookie": owner_cookie + f"; {settings.CSRF_COOKIE_NAME}={csrf}",
                    "X-CSRFToken": csrf,
                    "Content-Type": "application/x-www-form-urlencoded",
                    "X-Audit-Fixture": "original-header",
                    "User-Agent": user_agent,
                },
                reuse=conn,
            )
            assert status == 302, status
            peer_socket = conn.sock
            status, _ = request(
                "/trust/", headers={"User-Agent": user_agent}, reuse=conn
            )
            assert (
                status == 200 and peer_socket is not None and conn.sock is peer_socket
            )
        finally:
            conn.close()
        status, prefix = request(
            case_path, headers={"Cookie": owner_cookie}, streaming=True
        )
        assert (status, prefix) == (200, b":")
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline:
            with Reader() as reader:
                rows = reader.lookup(account_id=owner.pk).rows
                anonymous = [
                    reader.get(row.event_id)
                    for row in reader.lookup(ip="127.0.0.1").rows
                    if row.details.get("path") == "/trust/"
                ]
                if len(rows) == 2 and len(anonymous) == 1:
                    detailed = [reader.get(row.event_id) for row in rows]
                    break
            time.sleep(0.25)
        else:
            raise RuntimeError(
                "Expected one authenticated form and one authenticated stream event."
            )
        (form,) = [row for row in detailed if row.method == "POST"]
        (stream,) = [row for row in detailed if row.details["path"] == case_path]
        assert stream.status == 200
        assert anonymous[0].account_id is None
        assert anonymous[0].fingerprint == form.fingerprint and form.fingerprint
        assert anonymous[0].details["authentication"] == "anonymous"
        assert form.details["body"]["state"] == "complete", form.details["body"][
            "state"
        ]
        assert ["x-audit-fixture", "original-header"] in [
            [k.lower(), v] for k, v in form.details["headers"]
        ]
        assert owner_cookie.split("=", 1)[1] not in str(form.details)
        detail = f"/admin/request-activity/{form.event_id}/"
        assert request(detail, headers={"Cookie": owner_cookie})[0] in (302, 403)
        assert request(detail + "body/", headers={"Cookie": reviewer_cookie}) == (
            200,
            raw,
        )
        # Deleted cases remain visible in installation-wide request history.
        case.delete()
        assert (
            request(
                f"/admin/request-activity/{stream.event_id}/",
                headers={"Cookie": reviewer_cookie},
            )[0]
            == 200
        )
        assert request(detail + "body/", headers={"Cookie": reviewer_cookie}) == (
            200,
            raw,
        )
        status, _ = request(
            detail + "delete/",
            method="POST",
            data=urlencode({"confirm": str(form.event_id)}).encode("ascii"),
            headers={
                "Cookie": reviewer_cookie + f"; {settings.CSRF_COOKIE_NAME}={csrf}",
                "X-CSRFToken": csrf,
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        assert status == 302
        assert request(detail + "body/", headers={"Cookie": reviewer_cookie})[0] == 404
        assert not (bodies / f"{form.event_id}.body").exists()
        assert not (bodies / f"{form.event_id}.deleting").exists()
        with psycopg.connect(
            os.environ["PANDECT_REQUEST_ACTIVITY_DELETION_DSN"]
        ) as conn:
            assert conn.execute(
                "SELECT body_pending FROM request_activity.deletions WHERE event_id=%s",
                (form.event_id,),
            ).fetchone() == (False,)
        print(
            "Gunicorn, session attribution, stream disconnect, private body, "
            "admin and PostgreSQL ingestion: OK"
        )


if __name__ == "__main__":
    main()
