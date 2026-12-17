# Local development

Install Git, Make, Docker with Compose v2, and
[uv](https://docs.astral.sh/uv/getting-started/installation/) at the version in
[`mise.toml`](../mise.toml). uv manages Python, `.venv`, and dependencies.
If you use mise, run `mise install` for the pinned tools.

## Pre-release database baseline

Use a fresh database and empty Redis broker when coming from the old pre-release
schema. See the [migration baseline](architecture.md#primary-keys-and-the-initial-schema).
For an existing domain-app database, follow the
[upgrade procedure](operations.md#upgrades-and-hosted-deployment). Only releases
using the old PostgreSQL task queue need the [Celery cutover](operations.md#celery-queue-cutover).

## First run

Run these commands from the repository root for a new local installation.
The setup creates a private `.env` and stops if that file already exists.
For an existing installation, keep its secrets and follow the
[upgrade procedure](operations.md#upgrades-and-hosted-deployment).

```sh
uv sync --locked
make install-hooks
uv run --locked python - <<'PY'
import os
import secrets
from pathlib import Path

content = Path(".env.example").read_text()
for name in ("DJANGO_SECRET_KEY", "POSTGRES_PASSWORD"):
    content = content.replace(f"{name}=\n", f"{name}={secrets.token_urlsafe(50)}\n")
os.umask(0o077)
with Path(".env").open("x") as env:
    env.write(content)
PY
```

Once setup succeeds, start the stack.

```sh
make run
```

Use `make run` for subsequent starts and rebuilds. It builds first, then waits for
the worker's active jobs to finish before stopping web. It starts PostgreSQL
and Redis, applies migrations, queues message lead discovery and starts web
and the worker. Web checks the schema before serving requests. PostgreSQL retains
delivery records and Redis retains queued messages across rebuilds. Run one
rebuild at a time. If you interrupt the wait, let Docker finish stopping the
worker before retrying.
Check `/events/health/` for event listener readiness.

Run the [worker probes](background-tasks.md#startup-and-diagnostics) to verify
execution on both queues.
`docker compose stop` retains the database, evidence and Redis volumes.
For live worker and task events, start the [optional Flower dashboard](background-tasks.md#local-flower-dashboard).

If you customize private storage or service settings in a local Compose
override, align them across `web` and `worker`. See the
[upgrade steps for direct task dispatch](operations.md#switch-to-direct-task-dispatch)
and [installations with separate workers](operations.md#switch-to-one-local-celery-worker).

Open <http://localhost:8000/> (or the port in `PANDECT_WEB_PORT`) and create
an account. With the example settings, find the verification link in
`docker compose logs web` and open it to verify your email. Keep those logs
private. They can also contain invitation links. [Air-gap mode](operations.md#air-gap-mode)
writes account mail to private files and blocks case invitations from being sent.

Use debug mode only on a trusted local instance. Its Django Debug Toolbar
displays read-only request diagnostics. Reload to inspect a fresh request after
navigating within a case. Rebuild Compose with `make run` after changing templates
or assets. Host debug development serves source assets directly.

After verification, create a case from **All cases**, review its
[external services](cases.md#external-ai-and-hosted-search), then use **Add evidence**.
Ordinary investigators do not need staff permissions. See
[case workflows](cases.md), [evidence](evidence.md), and
[vehicle-location imports](vehicle-location-imports.md) for task-specific guidance.

To create an optional `/admin/` operator:

```sh
docker compose exec web python manage.py createsuperuser
```

Verify the account email at sign-in. For case records, even a superuser
needs [current case access](cases.md#django-admin).

## Run Python on the host

Keep the database and media together. Host Django defaults to the checkout's
`data/media`, while Compose uses `/app/data/media` on the named `app_data`
volume. Use a separate database and media directory for host development unless
both runtimes use the same persistent storage and keys. When switching back to
Compose, stop the host server and workers first. If a database already references
files in more than one root, include all of them in a
[coordinated backup](operations.md#capture-a-matching-backup).

The example assumes a separate checkout with its own `.env` from
[First run](#first-run). Stop before `make run`. Choose an unused
`POSTGRES_PORT` and a unique Compose project name for the host database.
The example below uses `pandect-host`. Keep using that project name to
reconnect to the same database.

Configure a dedicated, persistent Redis instance reachable from the host
before running commands that enqueue work. Use `PANDECT_CELERY_BROKER_URL`
if the address differs from `127.0.0.1:6379`. The Compose broker is private
to its containers. With the intended database and storage configured, run:

```sh
docker compose -p pandect-host up -d --wait db
uv run --locked --env-file .env python manage.py migrate
uv run --locked --env-file .env python manage.py queue_message_lead_scans
uv run --locked --env-file .env python manage.py runserver
```

The Compose web service serves pages and the case event stream on one loopback
port. Host-only `runserver` uses polling for activity updates. Use the Compose
stack to exercise push delivery.

Use `uv run --locked --env-file .env python manage.py <command>` for management
commands. Compose loads `.env` separately and uses database hostname `db`.
Start a worker for both queues in a separate terminal:

```sh
uv run --locked --env-file .env celery -A config.celery:app worker --queues default,analysis --concurrency 1
```

For independent capacity, start one worker process per queue with its own
`--queues`. Invitation mail is synchronous. See
[background tasks](background-tasks.md) for diagnostics, recovery, and pruning.

## Configuration

[`.env.example`](../.env.example) enables local debug and leaves Cloudflare
credentials blank. New cases start with **External services** on. Imported
cases start with it off. Direct uploads are disabled by default. Local case
search works without Cloudflare. Review the
[case controls](cases.md#external-ai-and-hosted-search) and separate setup
for [private search](cloudflare-search.md#configure-the-private-index),
[Evidence chat](cloudflare-agent.md#configure-the-private-route) and
[models](analysis.md#external-ai-configuration) before enabling providers.

| Variable | Behavior |
| --- | --- |
| `DJANGO_SECRET_KEY` | Required in every mode; generate a unique secret. |
| `DJANGO_DEBUG` | Defaults to `false`; `.env.example` enables local debug and console email. |
| `PANDECT_PUBLIC_ORIGIN` | Public HTTP(S) origin used for invitation, password reset and email verification links, including the scheme, host and optional port. Compose defaults to `http://localhost:<PANDECT_WEB_PORT>` and host Django to `http://localhost:8000`. Omit paths, credentials, queries, and fragments. |
| `DJANGO_ALLOWED_HOSTS` | Optional comma-separated override; defaults to the public-origin hostname and loopback names. |
| `DJANGO_CSRF_TRUSTED_ORIGINS` | Optional comma-separated override; defaults to the public origin. |
| `DJANGO_SECURE_HSTS_SECONDS` | Defaults to `86400` for an HTTPS public origin and `0` for HTTP. An explicit value overrides the default; Django must recognize HTTPS to emit the header. |
| `PANDECT_ALLOW_SIGNUPS` | Defaults to `true`; disable public registration with `false`. This also blocks registration by new invitees. |
| `PANDECT_AIRGAP` | Defaults to `false`. Set to `true` across web and workers to block optional external services. [Air-gap mode](operations.md#air-gap-mode) requires filesystem media and changes mail delivery. |
| `PANDECT_TRUSTED_PROXY_COUNT` | Proxy hops trusted by allauth for client IP detection. Defaults to `0`. Set only behind a [controlled proxy chain](operations.md#first-dokploy-deployment). |
| `POSTGRES_DB`, `POSTGRES_USER` | Default to `pandect`. |
| `POSTGRES_PASSWORD` | Required by Compose; use a generated local password. |
| `PANDECT_CELERY_BROKER_URL` | Private Redis broker shared by web and worker. Defaults to `redis://redis:6379/0` inside Compose and `redis://127.0.0.1:6379/0` on the host. Set explicitly for both Dokploy Applications. |
| `PANDECT_CELERY_CONCURRENCY` | Number of child processes in the local Compose worker's Celery prefork pool. Defaults to `2`. |
| `PANDECT_FLOWER_PORT`, `PANDECT_FLOWER_PASSWORD` | The optional [Flower dashboard](background-tasks.md#local-flower-dashboard) uses loopback port `5555` by default. Set a password before starting it. |
| `POSTGRES_HOST`, `POSTGRES_PORT` | Host commands default to `127.0.0.1:5432`; `POSTGRES_PORT` also selects Compose's loopback database port. Containers use `db:5432`. |
| `PANDECT_WEB_PORT` | Compose's loopback web port for pages and case events, default `8000`. |
| `PANDECT_MEDIA_BACKEND` | `filesystem` by default. Set `r2` with the credentials and bucket in [private Cloudflare R2 media storage](operations.md#private-cloudflare-r2-media-storage). Match the selection across web and workers. |
| `PANDECT_MEDIA_ROOT` | Private filesystem media root. Host default is `data/media` in the checkout. Compose defaults to `/app/data/media` inside the shared `app_data` mount. An override outside that mount needs its own private persistent mount shared by web and every worker. |
| `DJANGO_DEFAULT_FROM_EMAIL` | Optional sender override; defaults to `pandect@` followed by the public-origin hostname, or `pandect@localhost` for IP and `.localhost` origins. |
| `DJANGO_EMAIL_HOST`, `DJANGO_EMAIL_PORT` | SMTP host and port outside debug and air-gap modes. The host defaults to `localhost`. An unset or empty port uses `587` for STARTTLS or `465` for implicit TLS. |
| `DJANGO_EMAIL_SECURITY` | SMTP security outside debug and air-gap modes. Use `starttls` (default) or `implicit-tls`. Both use a ten-second timeout. |
| `DJANGO_EMAIL_HOST_USER`, `DJANGO_EMAIL_HOST_PASSWORD` | Operator SMTP credentials when debug is disabled. |

Empty host, CSRF-origin and sender overrides use their derived defaults.
Deployment-specific proxy trust, HTTPS redirect and HSTS settings are described
in [operations](operations.md#first-dokploy-deployment).

See [request handling](operations.md#upload-limits-and-request-handling) for
upload limits and [invitations and logs](operations.md#invitations-mail-and-private-logs)
for mail and private logging.

For port conflicts, set `POSTGRES_PORT` or `PANDECT_WEB_PORT` in `.env`. Containers
still use ports 5432 and 8000 internally. Align any explicit
`PANDECT_PUBLIC_ORIGIN` with the actual web address. Compose passes the variables
listed in [`compose.yaml`](../compose.yaml). Host and hosted processes read their
own environment. Keep configuration compatible across web and worker. If saved
execution settings no longer match, affected analysis stops recoverably and can
be submitted again.

Keep `.env`, databases, uploads, and backups out of Git. Put all test evidence and
validation output, including synthetic imports/exports, under ignored `data/`
or outside the checkout. Generate committed fixtures in code. See
[repository hygiene](validation.md#repository-hygiene) for commit/push hooks and limits.

## Clean up stale Git branches

Run `make prune` to fetch `origin` and remove stale remote-tracking references.
It deletes a local branch only when its `origin` upstream is gone and its commits
are in both `origin/main` and your current `HEAD`. It keeps `main`, branches
checked out in any worktree, and branches without an upstream. Squash merges
can leave commits outside the main branch's history, so review any branches
listed as kept. The command never deletes branches on the remote.

## Manage dependencies

Replace `package-name` and `tool-name` with the intended dependencies.

```sh
uv add package-name
uv add --dev tool-name
uv remove package-name
uv lock --upgrade-package package-name
uv sync --locked
```

Commit `pyproject.toml` and generated `uv.lock` together; never edit the lockfile
by hand. Use `uv lock --upgrade` for deliberate whole-graph updates. `--locked`
rejects stale lockfiles. Follow [architecture](architecture.md) for coordinated
runtime upgrades and run [validation](validation.md) before submission.
