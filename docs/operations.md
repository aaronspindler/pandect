# Compose operation and recovery

Use [local development](development.md#first-run) for setup and startup. Compose
binds application and database ports to loopback. Its development settings, console
email, and debug configuration are for local use.

```sh
docker compose ps
docker compose logs --tail 100 web worker task-publisher db redis
docker compose stop
docker compose down
```

`stop` and `down` retain `postgres_data` (PostgreSQL), `app_data` (private
evidence), and `redis_data` (the Celery broker). Never use `down --volumes`
on retained data.

The local Compose web command runs pending schema migrations after database
readiness and queues discovery of cases with dedicated message lead approval
before starting the ASGI web server. The singleton hosted worker also queues
discovery after migration. For a host-native release, run
`python manage.py queue_message_lead_scans` after `migrate`. Repeating the
command resumes eligible work. `/health/` checks
PostgreSQL. On startup failure, inspect the logs and configuration, then rerun
`make run`. Rotate existing database passwords in PostgreSQL before updating
`.env`. After startup, run the [queue execution diagnostic](background-tasks.md#startup-and-diagnostics).

Compose sets `PGOPTIONS=-c jit=off` for web queries and gives PostgreSQL 512 MiB
of dynamic shared memory. If PostgreSQL reports `could not resize shared memory
segment`, inspect `docker compose exec -T db df -h /dev/shm`. Capacity there is
separate from free space on the database volume.

## Switch to one local Celery worker

If your installed Compose configuration has a `worker-analysis` service, drain
both services and remove the retired containers using that configuration:

```sh
docker compose stop --timeout -1 worker worker-analysis
docker compose rm -f worker-analysis
```

Update the checkout. Remove the `worker-analysis` service from any local Compose
override and keep any required private mounts and settings on `worker`. If you
already updated, list the old containers with `docker compose ps --all --orphans`
and use `docker stop --timeout -1` and then `docker rm` on the listed
`worker-analysis` containers for this project.

Set [local worker concurrency](background-tasks.md#local-worker-concurrency) as
needed, run `make run`, and run the [probes for both queues](background-tasks.md#startup-and-diagnostics).
The worker consumes the existing Redis queues and pending deliveries.

## Case transfer

Case transfer is off by default. Use a compatible Pandect release on each
installation and confirm the source is on the supported
[migration baseline](architecture.md#primary-keys-and-the-initial-schema). The web and
worker need the same private filesystem, transfer settings, and app revision.
Apply the additive migrations through the regular release procedure before
enabling either process. The application image includes `age` and
`age-keygen`. For a host install, add these commands to the web and worker
service PATH using a maintained version with native X25519 support.

Generate a distinct native identity with `age-keygen` on each installation.
Store the `AGE-SECRET-KEY-` line as a private runtime secret in
`PANDECT_CASE_TRANSFER_IDENTITY_KEY` on web and worker, and set
`PANDECT_CASE_TRANSFER_ENABLED=true`. Use the operator's normal secret
storage. This identity wraps temporary recovery codes on that installation.
Drain or expire pending attempts before rotating it. Keep protected backups
of the database and private storage. Backups can retain staging files and
wrapped codes until their own retention period ends.

The encrypted package limit defaults to 64 MiB
(`PANDECT_CASE_TRANSFER_MAX_BYTES=67108864`) and can be raised to 1 GiB. With
JavaScript enabled, the upload form sends packages larger than 32 MiB as
separate authenticated requests. Allow 32 MiB plus up to 64 KiB of multipart
overhead per request at ingress. The form without JavaScript uploads the whole
file in one request, subject to the receiving proxy's body limit. Pandect
allows up to 180 seconds per request. Qualify the configured package and
request limits with a synthetic upload, including a lost response and retry.
Each attempt accepts one encrypted package.

Pandect writes version 1 packages when the case fits the encrypted package
limit, the 16 MiB metadata limit, and the 300,000-record limit. Larger cases use
version 2 with compressed metadata. Both installations need version 2 support
for those transfers. The receiving
installation still accepts version 1 packages. Version 2 supports up to
1,000,000 records and expanded metadata up to four times the installation's
encrypted package limit, capped at 2 GiB. Both versions support up to 10,000
original files. Check the limits at both installations before transferring a
large case.

`PANDECT_CASE_TRANSFER_STORAGE_BYTES` defaults to 1 GiB and must cover at
least four times the configured package limit. A standard export reserves two
times that limit and an import reserves four times. A version 2 attempt also
reserves space for the full expanded metadata limit. For example, with a 512 MiB
package limit, budget at least 4 GiB for one version 2 import. Increase the
budget for concurrent or unexpired attempts. Allow free disk space for request
spooling, private staging, and final copies.

Server staging expires after 24 hours. Use regular bounded cleanup to recover
space from expired, interrupted, and abandoned transfers. Preview it with
`python manage.py cleanup_case_transfers --dry-run` and run
`python manage.py cleanup_case_transfers --limit 100` to clean eligible
attempts and expired deletion fences. The command avoids live writers and
preserves committed originals. A deletion fence keeps only the case UUID and
deletion time, long enough to stop earlier attempts from recreating the case.
Keep the worker draining the normal queue for transfer jobs and immediate
cleanup on completion or cancellation. A package already downloaded remains
decryptable with its recovery code after server cleanup.

## Database backup and restoration

### Backup contents

Keep coordinated database, private-file, and Redis broker backups encrypted
off-host. Record the application revision, PostgreSQL and Redis versions, and
private storage roots with the snapshot. PostgreSQL holds accounts, case and
evidence metadata, captured text, and private task arguments and results.
With default Compose storage, `app_data` holds originals and derived files,
and `redis_data` holds Celery messages already published to the broker.

### Capture a matching backup

Use these commands when all private evidence for the database is under the
Compose `app_data` volume. If the database also uses host media, other mounts,
or external storage, coordinate an archive of every such root during the same
write outage and verify it before marking the snapshot complete. Stop any
additional writers, including host web, worker, and publisher processes,
before capturing the snapshot.

Run from the active local Compose checkout. Stop web writes, let workers
finish their active tasks, then stop the publisher and Redis in that order.
Each attempt uses a new owner-only directory. For a release that still uses
the PostgreSQL queue, follow that release's backup procedure instead.

```sh
(
  set -eu
  umask 077
  snapshot=$(mktemp -d "$HOME/pandect-backup.XXXXXXXX")
  printf 'Snapshot directory: %s\n' "$snapshot"

  docker compose stop web
  docker compose stop --timeout -1 worker
  docker compose stop task-publisher
  docker compose stop redis
  docker compose exec -T db sh -c \
    'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$snapshot/database.dump"
  docker compose run --rm --no-deps -T web tar -C /app/data -cf - . \
    > "$snapshot/app-data.tar"
  docker compose run --rm --no-deps -T redis tar -C /data -cf - . \
    > "$snapshot/redis-data.tar"

  docker compose exec -T db pg_restore --list < "$snapshot/database.dump" > /dev/null
  tar -tf "$snapshot/app-data.tar" > /dev/null
  tar -tf "$snapshot/redis-data.tar" > /dev/null
  touch "$snapshot/COMPLETE"
)
```

Use the snapshot after all three archive checks pass and `COMPLETE` exists. A capture
or check failure leaves the snapshot incomplete. Inspect the failure and retry
in a fresh directory. For a backup during normal operation, restart with
`docker compose up --wait` after inspection. During an upgrade, keep writers
stopped until the upgrade procedure says to restart them. Copy complete snapshots
off-host and test restoration to qualify recovery.

### Restore in a separate Compose project

Use a trusted completed snapshot and matching application, PostgreSQL, and Redis
versions. The example restores the default Compose volume layout. Restore every
other recorded private storage root and preserve its storage keys before starting
web. Follow [local setup](development.md) for a separate owner-only recovery
environment with fresh secrets, closed signups, and external services unset.
Clear production Django, PostgreSQL, Pandect, and Compose shell overrides. Use
a new project name with fresh volumes and its own isolated Redis service.

```sh
(
  set -eu
  snapshot=/absolute/path/to/completed-snapshot
  recovery_env=/absolute/path/to/recovery.env
  recovery_project=pandect-recovery-$(date -u +%Y%m%d%H%M%S)

  recovery() {
    POSTGRES_PORT=0 PANDECT_WEB_PORT=0 \
      docker compose -f compose.yaml --env-file "$recovery_env" -p "$recovery_project" "$@"
  }

  test -f "$snapshot/COMPLETE"
  existing_volumes=$(docker volume ls -q --filter "label=com.docker.compose.project=$recovery_project")
  test -z "$existing_volumes"
  printf 'Recovery project: %s\n' "$recovery_project"

  recovery up -d --wait db
  recovery exec -T db sh -c \
    'pg_restore --single-transaction --no-owner --no-privileges -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
    < "$snapshot/database.dump"
  recovery run --build --rm --no-deps -T web tar -C /app/data -xf - \
    < "$snapshot/app-data.tar"
  recovery run --rm --no-deps -T redis tar -C /data -xf - \
    < "$snapshot/redis-data.tar"
  recovery run --rm --no-deps -T web python manage.py migrate --check

  recovery up -d --wait web
  recovery port web 8000
)
```

Web starts on a random loopback port after all restores succeed. Redis, the
publisher, and workers remain stopped during verification. Verify records and original
checksums. On failure, inspect the isolated project and retry in a fresh one.
Retain the original project and volumes until recovery is qualified. To stop
recovery, repeat its Compose flags with `stop`.

Before enabling workers or resuming use, inspect queued/running tasks for replay
of external effects. Follow [background recovery](background-tasks.md) and run the
worker diagnostic after startup. External storage needs coordinated snapshots,
restoration, and preserved storage keys. See
[evidence lifecycle and cleanup recovery](evidence.md#private-storage-and-deletion).

## Upgrades and hosted deployment

Before upgrading, [capture a matching backup](#capture-a-matching-backup) and
leave all writers stopped until migration and verification finish. If the old
Compose project has separate `proxy` and `events` services, stop them with
the old Compose file so web can bind the loopback port. On hosted upgrades,
route `/events/` to the web Application. Inspect
`migrate --plan` and the migration files for schema locks, retained-data
backfills, and rollback constraints. Catalogue backfills use saved results
and can take longer with more findings. For an interrupted concurrent index
build, check whether an invalid index remains before retrying. Earlier
application images may be incompatible after a migration. If reversing the
full migration plan would remove retained data or cannot be done safely,
qualify restoration from the matching backup in a separate environment.
For rollback to a worker that predates case approval, cancel queued external
work or disable outbound analysis before starting that worker.

Use the [Celery queue cutover](#celery-queue-cutover) when upgrading a release
that uses the PostgreSQL task queue.

For the upgrade to named Celery deliveries, drain and stop every old worker,
then stop the old publisher before starting the new release. New workers accept
the existing `pandect.execute` messages in Redis. A previous worker cannot
consume named messages. For rollback, stop the new publisher, then drain the
broker with the new workers before starting the previous workers and publisher.

If the retired Instagram pilot was enabled, run these commands from the old
checkout before capturing the backup:

```sh
docker compose --profile instagram-pilot stop --timeout -1 instagram-worker
docker compose --profile instagram-pilot stop instagram-pilot
```

Remove the retired profile and its settings from the environment before starting
the new release. The upgrade drops the pilot tables, including captures and
comparisons, and removes its queue deliveries.

When moving a PostgreSQL 18 installation from the former vector-based search,
keep the same data directory, volume, and architecture. Before migration, record
the running app and database images and the retained evidence, findings, reviews,
and chat inventory. Restore the paired database and media backup in isolation
with those images. Compare inventory and original checksums, and reopen saved
citations before proceeding. The hosted-search migration removes rebuildable
search data, disables External AI, and preserves evidence, findings, reviews,
and saved chat. Verify the retained inventory and citations before the owner
reviews and enables the new destinations. For rollback, restore the same paired
backup with the previous app and database images. If other
applications share the vector extension, keep a compatible database image or
move those applications before switching to the standard image. For an older
pre-release schema, follow the [fresh baseline](architecture.md#primary-keys-and-the-initial-schema).

After reviewing dependency and runtime compatibility, run:

```sh
docker compose build
docker compose run --rm --no-deps web python manage.py migrate --noinput
```

Verify the migrated inventory and original checksums, then run
`docker compose up --no-build --wait` and check worker execution.

Gunicorn serves the application; WhiteNoise serves build-collected public assets.
Rebuild after template/static changes and deploy matching templates/hashed-asset
manifests. Host production installs need `python manage.py collectstatic --noinput`
before serving. Never publish private evidence through a proxy or public bucket.

`compose.yaml` is for local development. Use the [Dokploy recipe](#first-dokploy-deployment)
for hosting. Other hosts need HTTPS, allowed hosts, secure secrets, SMTP, matching
`PANDECT_PUBLIC_ORIGIN`, private persistent storage and Redis, and coordinated
backups. Apply migrations before starting web, the publisher, and workers. Debug
defaults off, requiring HTTPS session and CSRF cookies. Run
`python manage.py check --deploy` with actual configuration and resolve findings.
Trust proxy headers only behind a controlled proxy.

## Private Cloudflare R2 media storage

Cloudflare R2 is an optional Django media backend. Keep the bucket private with
its `r2.dev` URL disabled and no public bucket domain. Create a Cloudflare R2
[account API token](https://developers.cloudflare.com/r2/api/tokens/) with
**Object Read & Write** on the media bucket only. Set these values in both web
and worker. In Dokploy, the Applications can reference shared values from the
Project Environment using `${{project.VARIABLE_NAME}}`.

| Variable | Value |
| --- | --- |
| `PANDECT_MEDIA_BACKEND` | `r2` on both applications after the storage cutover. Defaults to `filesystem`. |
| `PANDECT_R2_ACCOUNT_ID` | Cloudflare account ID for the bucket's default S3 jurisdiction. |
| `PANDECT_R2_BUCKET` | Private bucket name, such as `openpandect`. |
| `PANDECT_R2_ACCESS_KEY_ID` | R2 S3 Access Key ID. |
| `PANDECT_R2_SECRET_ACCESS_KEY` | R2 S3 Secret Access Key. |

Pandect uses the account's HTTPS R2 S3 endpoint. It creates short-lived signed
GET URLs for server-side reads and continues checking case access on every
browser download, preview, and playback request. Keep signed URLs and storage
credentials out of logs. Reserve private temporary disk space for seekable media
reads, up to the per-file limit per concurrent read. The database, public static
assets and Redis retain their own storage. Encrypted case transfer requires
filesystem media storage.

### Move an existing installation to R2

1. Qualify a compatible application image in filesystem mode first. When
   upgrading from the PostgreSQL task queue, complete the
   [Celery cutover](#celery-queue-cutover) before switching storage. Confirm the
   bucket and its `evidence/` prefix are dedicated to this installation.
2. Schedule a write outage. Stop web writes, drain the worker, then stop it and
   any other process that writes or deletes media. Capture and verify a matching
   PostgreSQL and filesystem media backup. Keep the original volume during and
   after the copy. Inventory the media root and confirm its `evidence/` tree
   contains the retained files, including archived evidence and derivatives.
3. From an operator host with read-only access to the media snapshot, configure
   an [Rclone R2 remote](https://developers.cloudflare.com/r2/examples/rclone/)
   named `pandect-r2` using bucket-scoped credentials. With the default media
   path visible on that host, copy and verify the exact keys. Substitute the
   actual source path and bucket name when they differ.

   ```sh
   rclone copy --immutable --s3-no-check-bucket \
     /app/data/media/evidence pandect-r2:openpandect/evidence
   rclone check --download /app/data/media/evidence pandect-r2:openpandect/evidence
   ```

   Both commands must succeed. The download check compares contents and flags
   missing or unexpected objects. Keep its output private. If a key conflicts or
   the inventories differ, reconcile the files before starting either app on R2.
4. Set the same R2 configuration in web and worker before restarting either.
   Verify a retained download and preview, an audio seek if applicable, and a
   synthetic upload and its checksum. Confirm an unsigned request to the R2 S3
   endpoint cannot retrieve the probe object and a signed GET can. Check that
   the normal Pandect download route denies a user without current case access.
   Reopen writes after those checks pass.

Include private R2 objects in coordinated backups after cutover. Keep the
filesystem snapshot paired with its original database snapshot. If R2 accepted
later writes, coordinate rollback with an authoritative media copy and a matching
database state before restarting on filesystem storage.

## Celery queue cutover

Use a maintenance window for the first upgrade from the PostgreSQL task queue.
Provision the private, persistent Redis broker and configure its URL for the new
release. Quiesce the previous web release and any other processes that submit
work. Let the old workers finish active jobs and then stop them. Keep the old
checkout and take a matching PostgreSQL and evidence backup using its own
backup instructions. Restore that backup in isolation with the previous images
to qualify rollback before applying the migration.

The migration copies supported `READY` deliveries, including scheduled ones,
into the new delivery outbox with their original IDs, queue names, priorities and
due times. It renames the original table to `pandect_legacy_task_delivery` in the
same transaction, fencing old queue writes. Old `RUNNING` deliveries and
completed history remain in the private archive. Review any interrupted attempts
using [operation-specific recovery](background-tasks.md#failure-inspection-and-recovery).
The migration stops if another process holds a conflicting table lock or a
pending delivery is unsupported. Keep the old release quiesced and inspect the
blocking process or identified delivery before retrying.

For Compose, apply the [upgrade procedure](#upgrades-and-hosted-deployment) with
the previous services stopped. For the existing hosted deployment, set
`PANDECT_PRODUCTION_DATABASE_BASELINE=domain-apps-v1-celery` in GitHub's
`production` environment after completing the maintenance preparation. The
worker-first CD rollout migrates the queue while the previous web release is
offline. Verify both queues and the retained evidence before reopening traffic.
Keep the archive for recovery. To roll back to the older release, restore the
matching pre-cutover database and evidence backup with the previous images.

## First Dokploy deployment

After CI checks pass, CD publishes one multi-platform GHCR image and resolves its
immutable digest. Dokploy runs native **worker** and **web** Applications plus
private **PostgreSQL** and **Redis** resources.

1. In the production project, create a managed PostgreSQL resource using the
   digest-pinned PostgreSQL image from the `db` service in [Compose](../compose.yaml),
   with a new database, role, and strong password.
   Keep it private; use its internal hostname and port 5432 in the application
   configuration. For a new PostgreSQL 18 resource, mount a named volume at
   `/var/lib/postgresql` and verify that `SHOW data_directory` points inside
   it. Check the mount explicitly when using a custom image. For an existing
   resource whose volume is mounted directly at `/var/lib/postgresql/18/docker`,
   preserve that exact volume and mount during the upgrade.
   Provision a dedicated private Redis broker with a persistent volume at
   `/data`, append-only persistence (`appendonly yes`, `appendfsync always`),
   and `maxmemory-policy noeviction`. Keep Redis off the public network and
   size memory and storage for the backlog.
2. Create native Docker Applications named `web` and `worker` on the
   intended deployment server. Configure one replica each. Use the same
   `ghcr.io/<owner>/<repository>@sha256:<digest>` image for both.
   Leave web's Command and Arguments overrides empty so it uses the image's
   default Gunicorn command. Set worker's Command to `sh` and Arguments to the
   single entry `/app/scripts/docker-entrypoint-worker.sh`. Configure the web
   Application's native HTTP health check against
   `http://127.0.0.1:8000/health/`. Keep worker rollout stop-first, with a
   15-minute Swarm stop grace period, and web start-first.
3. Copy [`.env.dokploy.example`](../.env.dokploy.example) into the web and worker
   environments, replacing blank secrets and the database hostname. Debug defaults
   off; this example closes signups and uses
   `PANDECT_PUBLIC_ORIGIN=https://openpandect.com`. The public origin supplies the
   default allowed host, CSRF origin and email sender; optional explicit overrides
   support other deployment requirements. Set `PANDECT_CELERY_BROKER_URL` in
   the worker environment to its private Redis endpoint and logical database.
   Store broker credentials as runtime secrets. Use authenticated Redis and
   configure certificate verification when connecting with TLS.
4. Mount the same private persistent named volume at `/app/data` in web and
   worker. Keep them on the same server and storage-owning Swarm node;
   local named volumes are not shared between nodes. The application UID must
   own the mount. No public route may serve that directory. To put media in an
   external bucket, follow [private Cloudflare R2 media storage](#private-cloudflare-r2-media-storage).
5. Configure `openpandect.com`, path `/`, container port `8000` on the web
   Application through Dokploy's native Domains settings. Follow the existing
   Cloudflare ingress setup: internal HTTP, HTTPS and HTTP-to-HTTPS redirection at the
   public edge. Use Dokploy's settings for Traefik. Serve `/events/` through the
   same web route and stream `text/event-stream` without caching or buffering.
   Keep the worker, database, and broker private.
6. Deploy the singleton worker first. Its startup verifies the broker, applies
   migrations, emits `PANDECT_WORKER_PREPARED <APP_COMMIT_SHA>`, and starts the
   publisher and one Celery worker serving both `default` and `analysis`.
   Confirm the new worker's running task, image digest, and release marker.
   Deploy web and check the expected commit on both `/health/` and
   `/events/health/`. The latter becomes ready once the web process subscribes
   to PostgreSQL notifications.

Each ASGI web worker maintains one PostgreSQL LISTEN connection and admits up to
64 simultaneous case streams. Excess connections and interrupted streams fall
back to the activity endpoint. If investigators see delayed updates, check
`/events/health/`, then confirm the proxy flushes event responses and forwards
the session cookie on the same origin. Event delivery uses normal case access.

Disable native push autodeployment; GitHub CD owns activation after CI. Application
releases preserve the independently provisioned database and broker. The
singleton, stop-first worker owns migrations. Run the first
[Celery cutover](#celery-queue-cutover) in maintenance. Subsequent migrations
must support the running web release.

Closed registration blocks new invitees from registering. Configure SMTP
before account verification, password resets or invitations. When enabling
[external AI](analysis.md#external-ai-configuration), give web and worker
matching provider settings.

Set `DJANGO_TRUST_PROXY_HEADERS=true` only where the controlled ingress supplies
`X-Forwarded-Proto`. The example enables it and sets one-day HSTS. Django emits
HSTS on requests it sees as secure. `DJANGO_SECURE_SSL_REDIRECT` defaults off
because the edge redirects. Verify redirects, HSTS and sign-in CSRF on the
actual domain.

`PANDECT_TRUSTED_PROXY_COUNT=0` uses the connected address for allauth rate
limits. Set a hop count only for a fixed, trusted chain that supplies genuine
client addresses and blocks direct origin access. Test distinct clients and
forged forwarding headers. Authentication rate limits share Django's PostgreSQL
cache, created by normal account migrations. Staff, model permissions and
current case access govern administration.

After activation, run in the deployed web Application terminal:

```sh
cd /app
python manage.py check --deploy
python manage.py migrate --check
python manage.py check_task_worker --timeout 30
python manage.py check_task_worker --queue-name analysis --timeout 30
```

`/health/` checks PostgreSQL and reports the build commit. Use worker probes for
release verification and `check_task_worker --status` for read-only inspection.
Verify running-task digests/commit, marketing pages (`/`, `/evidence/`,
`/trust/`, `/roadmap/`), the `/product/` redirect, static assets, and
closed signup on the live deployment.

Stop web writes, drain the worker and stop its publisher, then stop the broker
and capture the managed PostgreSQL, evidence, and Redis data as one snapshot.
Retain private off-host copies. Preserve resource identities, volume names,
server, and placement across redeploys. Use the managed resources' own backup
and restore commands. Restore with the matching application revision.

### Continuous deployment

The [CD workflow](../.github/workflows/cd.yml) accepts successful CI runs
from upstream `main` pushes. Its secret-free preflight verifies the triggering
CI attempt and its tested commit. A confirmed documentation-only run skips
publication and deployment. See [CI classification](validation.md#documentation-only-runs).

For application runs, native Linux AMD64 and ARM64 builds publish
`build-<CI run ID>-amd64` and `build-<CI run ID>-arm64`. CD combines them under
`build-<CI run ID>`, verifies both platforms and records the immutable digest.
Both Applications run that digest. Versions and source commits are embedded
in the image and OCI labels, and appear as `version` and `commit` on
`/health/`. Local builds default to version `dev`, and use `unknown` when
no source commit is supplied.

Under GitHub **Settings → Environments → production**, set **Deployment branches
and tags** to **Selected branches and tags** and allow only the protected
`main` branch. Store the following values as **environment secrets** in
`production` and remove any repository-level duplicates. Verify a test workflow
on an unapproved branch cannot use the environment before supplying credentials.
See [GitHub's deployment branch and environment settings](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments).

| Secret | Value |
| --- | --- |
| `DOKPLOY_URL` | HTTPS Dokploy origin, without `/api`. |
| `DOKPLOY_API_KEY` | Operator API key permitted to update/deploy these applications and read deployment/task status. |
| `DOKPLOY_WEB_APPLICATION_ID` | Existing native web Application ID. |
| `DOKPLOY_WORKER_APPLICATION_ID` | Existing native worker Application ID. |
| `DOKPLOY_REGISTRY_PASSWORD` | Registry credential with read access to the private GHCR package. |

The registry username is the repository owner. CD publishes with its scoped GitHub
token; Dokploy's long-lived pull credential stays in secrets and Docker provider
configuration. The helper preserves operator-owned environments, mounts, domains,
database, and secret-store settings; it never redeploys PostgreSQL.

CD queues releases without cancelling active ones. Commit ancestry guards
prevent an older source from replacing a newer attempted rollout. Confirm the
[database baseline](architecture.md#primary-keys-and-the-initial-schema) and
provision private Redis before setting the `production` environment variable
`PANDECT_PRODUCTION_DATABASE_BASELINE=domain-apps-v1-celery`. Existing releases
using the PostgreSQL queue also require the [cutover preparation](#celery-queue-cutover).
The deployment helper checks this value before updating Dokploy.

The helper records each rollout as an explicit GitHub deployment, tied to the
tested commit, image digest, CI run and candidate version. The newest record
informs future CI classification. It stays uncertain until both services pass
verification and the helper records success.

The singleton worker updates stop-first, migrates and emits its release marker.
Its Swarm task must stay on the expected image for 60 seconds before web
updates start-first. CD checks web task stability and the expected commit on
both public health endpoints. Run a worker probe per queue to verify queue
execution.

Successful GitHub releases use consecutive `v1.N` versions beginning at `v1.0`.
After deployment, CD promotes the verified digest to the candidate version tag
and publishes a GitHub release pointing to the exact tested commit. Release
publication consumes the version number. Interrupted publication can leave
the promoted image in place. Inspect the current deployment, tag and release,
then use **Re-run failed jobs** for a failed publication after a successful
rollout. A matching Git tag can be reused. Conflicts, drafts and sequence gaps
require operator review. The helper leaves existing releases and tags intact.

If a deployment times out, inspect the native task and deployment status
before retrying. It may still be running. Re-running all jobs repeats the
eligibility checks.

## Upload limits and request handling

Ordinary uploads stream one file per request, with a 1 GiB per-file limit. The
browser queues up to 100 sequential requests. Message screenshot imports accept
up to eight files per request, with 8 MiB per file and 32 MiB total. Captured
text, manually added messages and supplied transcripts allow 10 MiB UTF-8.
These application limits are defined in
`config/settings.py`, not environment variables. Django's memory threshold controls
temporary storage, not file size. Call audio uses normal file limits/private
storage; transcription is a separate [analysis operation](analysis.md).

Multipart file parts require an active authorized account before temporary
storage. Product uploads check account access before CSRF parses the body and
current owner/editor case access before accepting a file part; anonymous,
unverified, viewer, unrelated, and revoked requests are rejected before file
bytes are written. In admin, adding a file requires staff access, permission to
add that evidence type, and an editable case. The form validates the selected
case before saving. The ASGI handler leaves bodies unread on public read-only
routes. Ordinary forms have a 256 KiB request limit. Authorized evidence
intake and administration retain their larger input limits. The signed Agent
callback checks authorization before reading its JSON body and accepts up to
96 KiB. The server checks both the declared length and bytes received. Each web
process admits up to eight public and sixteen verified body requests at once,
with read deadlines of 30 and 180 seconds respectively. Budget
temporary disk for each concurrent authorized upload because
the raw multipart body and Django's parsed upload can coexist while the original
is saved. Private downloads stream in bounded chunks. Configure request size and
concurrency limits at ingress as well, since proxies can buffer requests.

Use the [vehicle CSV](vehicle-location-imports.md) and
[message and call CSV](evidence.md) guides for specialized intake limits and
review. Individual analysis methods apply their own parser bounds.
Back up staged rows, interpretations and provenance with the database and
private files.

Configure the serving proxy/CDN to limit the entire request body as well. With the
1 GiB file limit, use a 1,026 MiB request cap to leave room for ordinary metadata
and multipart overhead. Providers with smaller request caps require an ingress
that supports the intended upload size. Keep request and application limits aligned.
Ensure upstream request timeouts permit a bounded upload and original save. The
image's Gunicorn timeout is 180 seconds, matching the enhanced upload request
window. Case imports use the [transfer request limits](#case-transfer).
Provide a safe 413 response at the proxy. Unknown responses retain a frozen
submission ID so retry can reconcile a committed record without creating another.

## Invitations, mail, and private logs

Set `PANDECT_PUBLIC_ORIGIN` to the external HTTP(S) origin, without path/credentials;
invitation email uses it instead of the Host header. Invitations require verified
recipient email and expire after seven days. After
delivery failure, fix SMTP before owner-initiated resend. Sign-in resumes invitations
through the session, without tokens in login URLs.

Configure [SMTP settings](development.md#configuration) before sending mail.
Local debug console mail prints private verification and invitation links.
Keep those logs private.

For Cloudflare Email Sending, onboard the domain used by the sender address.
Set `DJANGO_EMAIL_HOST` to `smtp.mx.cloudflare.net` and `DJANGO_EMAIL_SECURITY`
to `implicit-tls`. Leave `DJANGO_EMAIL_PORT` unset or set it to `465`. Set
`DJANGO_EMAIL_HOST_USER` to `api_token` and store an account token with Email
Sending Edit permission as the runtime secret `DJANGO_EMAIL_HOST_PASSWORD`.
Keep Email preview off in Cloudflare because account emails contain one-time links.
[Cloudflare SMTP documentation](https://developers.cloudflare.com/email-service/api/send-emails/smtp/)

Case, account, and invitation responses disable caching and default to
`Referrer-Policy: same-origin`. This preserves native same-origin form CSRF
validation while suppressing referrers to other origins. Explicit external source
links use `noreferrer`. Approved tile redirects use origin-only referrers. Do not
cache authenticated case material at a reverse proxy or CDN. Preserve
`config.privacy.PrivateAccessLogger` when
overriding the Gunicorn command. Gunicorn and application log filters strip
query strings and redact bearer tokens in invitation, email confirmation, and
password reset URLs. Configure equivalent redaction of request targets and
referrers at the ingress, CDN, and log collector for these route families:

- `/invitations/<token>/`
- `/accounts/confirm-email/<key>/`
- `/accounts/password/reset/key/<uid>-<key>/`

Strip query strings from case search and suggestion URLs. Their `q` values
can contain names, identifiers and evidence text. For case map tile redirects,
omit the query string and the response `Location` header, which include the
viewed tile coordinates. Keep evidence bodies, passwords, cookies and bearer
tokens out of telemetry.

The optional [request activity log](request-activity.md) has its own private
spool, database, and operator permissions. Follow its setup and recovery guide
when enabling it on a hosted web service.

Reference: [Django deployment checklist](https://docs.djangoproject.com/en/6.1/howto/deployment/checklist/).
