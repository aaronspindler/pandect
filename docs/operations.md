# Pandect operations and recovery

- For an existing installation, start with [backup and restoration](#database-backup-and-restoration)
  and [upgrades](#upgrades-and-hosted-deployment).
- For hosting, see [Dokploy setup](#first-dokploy-deployment),
  [worker migrations](#hosted-migrations) and [continuous deployment](#continuous-deployment).
- For data handling, see [case transfer](#case-transfer), [air-gap mode](#air-gap-mode),
  [R2 media](#private-cloudflare-r2-media-storage), [upload limits](#upload-limits-and-request-handling)
  and [mail and private logs](#invitations-mail-and-private-logs).

## Local Compose services

Use [local development](development.md#first-run) for setup and startup. Compose
binds application and database ports to loopback. Its development settings, console
email, and debug configuration are for local use.

```sh
docker compose ps
docker compose logs --tail 100 web worker db redis
```

Use `docker compose stop` to stop the services or `docker compose down` to
remove their containers and networks. Both retain `postgres_data` (PostgreSQL),
`app_data` (private evidence) and `redis_data` (the Celery broker). Never use `down --volumes`
on retained data.

Docker restarts the local services that were running when the engine shut down.
Services stopped explicitly stay stopped until started again. To apply the
restart policy to existing database and web containers without recreating them,
run `docker update --restart unless-stopped $(docker compose ps -aq db web)`.

`make run` waits for PostgreSQL and Redis, applies pending migrations in a
one-off container, and queues discovery for
[automatic message leads](analysis-communications.md#automatic-message-leads)
before starting the ASGI web server. In Dokploy, the singleton
[hosted worker](#hosted-migrations) runs migrations and queues discovery
before starting Celery. For a host-native release, run
`python manage.py queue_message_lead_scans` after `migrate`.
Repeating the command resumes eligible work. `/health/` checks PostgreSQL.
If local startup fails, check the logs and configuration before rerunning
`make run`. Rotate existing database passwords in PostgreSQL before updating
`.env`. After startup, run the [queue execution diagnostic](background-tasks.md#startup-and-diagnostics).

Compose sets `PGOPTIONS=-c jit=off` for web queries and gives PostgreSQL 512 MiB
of dynamic shared memory. If PostgreSQL reports `could not resize shared memory
segment`, inspect `docker compose exec -T db df -h /dev/shm`. Capacity there is
separate from free space on the database volume.

## Application logs

Follow the web and worker console streams together:

```sh
docker compose logs --follow --tail 100 web worker
```

In Dokploy, open **Logs** for both Applications. Pandect records HTTP requests,
account and authentication activity, case and evidence changes, private file
operations, external provider calls, service readiness, and background work.
Records include a timestamp, severity, logger, and process ID. Search by
`event` to find a kind of activity, or by a model reference such as
`target=AnalysisRun/RUN_UUID` to follow a record across processes.

Each origin HTTP request gets a generated `request_id`. Filter by that ID to
connect the named route, response status, timing, and the application events
emitted while handling it. ASGI reports bytes handed to the server and marks
incomplete responses as interrupted. Case event streams queue an opening notice
when console capacity is available. The private request audit finalizes before
the dispatcher waits for console output. The host Django server records when
its application prepares a response.
Jobs handled later can be followed by their model or delivery UUID. See
[worker diagnostics](background-tasks.md#failure-inspection-and-recovery).

The request summary uses named routes and operational counts. Raw URLs, query
strings, client IPs, headers, and request or response contents are omitted.
Application events use fixed operation and error codes, status, counts,
durations, and typed UUIDs where available. Exception diagnostics use the
exception class and code location. Keep the console streams private because
UUIDs identify internal records. The optional
[request audit](request-activity.md) stores detailed records in PostgreSQL for
installation superusers. Local debug console email can contain private links.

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
The worker consumes the existing Redis queues. See
[direct dispatch cutover](#switch-to-direct-task-dispatch) for deliveries the
previous publisher had yet to send.

## Case transfer

Case transfer is off by default. Use a compatible Pandect release on each
installation and confirm the source is on the supported
[migration baseline](architecture.md#primary-keys-and-the-initial-schema).
Case transfer requires `PANDECT_MEDIA_BACKEND=filesystem`. Web and worker
must share private media storage, transfer settings and the same app revision.
Apply the additive migrations through the regular release procedure before
enabling either process. The application image includes `age` and
`age-keygen`. For a host install, add these commands to the web and worker
service PATH using a maintained version with native X25519 support.

Generate a distinct native X25519 identity with `age-keygen -pq=false` on each
installation. For older X25519-only releases without this flag, use `age-keygen`.
Store the `AGE-SECRET-KEY-` line as a private runtime secret in
`PANDECT_CASE_TRANSFER_IDENTITY_KEY` on web and worker, and set
`PANDECT_CASE_TRANSFER_ENABLED=true`. Use the operator's normal secret
storage. This identity wraps temporary recovery codes on that installation.
Drain or expire pending attempts before rotating it. Keep protected backups
of the database and private storage. Backups can retain staging files and
wrapped codes until their own retention period ends.

Approve packages from a trusted, authorized source before allowing import.
Confirm the whole encrypted package's SHA-256 with the source operator through
a trusted channel. Add the 64-digit hash to the comma-separated destination
setting `PANDECT_CASE_TRANSFER_TRUSTED_SHA256` on web and worker. Remove
approvals when the transfer window closes. Exports display the hash on their
status page. A trusted source operator can also compute the encrypted file's
SHA-256 for an existing version 1 or 2 package. A current local export already
proves origin for the same case owner. If the local export record is unavailable,
approve its exact package hash through the same operator process. Pandect
rechecks approval before decrypting the package and before publishing records.
If the original owner restores a case on the same installation, future exports
keep that owner's new work separate from the imported historical attribution.

Every installation accepts encrypted case packages up to 4 GiB
(4,294,967,296 bytes) when transfer is enabled. The same limit applies to
exports. Individual originals still have a 1 GiB limit. Pandect ignores the
former `PANDECT_CASE_TRANSFER_MAX_BYTES` environment variable. Upload attempts
started before an upgrade keep their original limit. Start a new import to
use the higher limit.

With JavaScript enabled, the upload form sends packages larger than 32 MiB as
separate authenticated requests. Allow 32 MiB plus up to 64 KiB of multipart
overhead per request at ingress. The form without JavaScript uploads the whole
file in one request. For full-size uploads without JavaScript, allow 4 GiB
plus 64 KiB on the case upload route. Pandect allows up to 180 seconds per
request. Verify the proxy limits with a synthetic upload, including a lost
response and retry. Each attempt accepts one encrypted package.

Pandect writes version 1 packages when the case fits the encrypted package
limit, the 16 MiB metadata limit, and the 300,000-record limit. Larger cases use
version 2 with compressed metadata. Both installations need version 2 support
for those transfers. The receiving installation still accepts version 1
packages. Version 2 supports up to 1,000,000 records and up to 2 GiB of
expanded metadata. Both versions support up to 10,000 original files. Check
the limits at both installations before transferring a large case. A package
with linked audio or video from a message HTML import requires a receiving
version that supports those attachment links.

For [DROID comparisons](analysis-extraction.md#check-file-formats-against-droid),
[attachment comparisons](analysis-extraction.md#find-a-file-in-email-attachments)
and [email reference and exhibit checks](analysis-extraction.md#check-email-references),
the destination repeats each distinct ordered selection and settings locally
against the staged originals, including archived acquisitions. It checks method
version, source provenance, status and the complete result. A missing source
leaves the history unavailable. Allow up to 128 file reads and 256 MiB across
these selections per package and 45 seconds of verification, checked between
files and results. A mismatch or exceeded limit stops the import. Keep the
original case and package. Check both installation versions, the supported
input limits and the number of distinct selections before retrying.

The destination checks saved Evidence chat counts locally before publishing
the case. It shares one result across identical searches and allows up to
128 distinct searches and 45 seconds for the package. Only matching totals
and coverage are tied to the new case revision. A count that cannot be
verified stays unavailable. Import does not contact a search or model provider.

Import also verifies [app order reviews](analysis-extraction.md#app-order-history)
against the staged originals. Both package formats allow up to 128 document
reads, 256 MiB of input and 45 seconds of order checks per import attempt.
The clock is checked before each read, before starting a parser and after
each report. A running parser can finish after the deadline, subject to its
own timeout. Exceeding a limit stops import before publication.

Identical methods, ordered inputs and parameters share one extraction within
that attempt. Pandect retains only the verification digests in memory and
checks every saved result and its provenance. A changed selection or order
counts again. The source stays available if verification fails.

The shared staging budget defaults to 40 GiB, enough for two version 2
imports. A standard export reserves 8 GiB and an import reserves 16 GiB.
Version 2 reserves another 2 GiB for expanded metadata and 256 MiB for a
disk-backed index, bringing one import to 18.25 GiB. Once an export is ready,
only its encrypted package counts toward the budget until cleanup.

Set `PANDECT_CASE_TRANSFER_STORAGE_BYTES` on web and worker to customize
the budget. Pandect raises smaller positive values to 18.25 GiB so one
version 2 import fits. Allow extra capacity for concurrent attempts and
retained exports. Reservations do not preallocate disk space. Check available
space for request spooling, private staging, and final copies before upgrading.

Server staging expires after 24 hours. A scheduled delivery clears staging
after any active writer releases it. An account can reserve space for two
unexpired attempts per direction. Verification and publication share one
installation-wide processing slot with large case deletion. Keep both worker
queues active. The daily limits below apply when work is reserved. Retrying
interrupted verification or publication reserves that work again.

| Limit per UTC day | Per account | Per installation |
| --- | ---: | ---: |
| Attempts in each direction | 8 | 32 |
| Verification attempts | 8 | 32 |
| Bytes submitted for verification | 8 GiB | 32 GiB |
| Publication attempts | 4 | 16 |
| Records submitted for publication | 2,000,000 | 8,000,000 |

Preview eligible cleanup with
`python manage.py cleanup_case_transfers --dry-run` and run
`python manage.py cleanup_case_transfers --limit 100` to clean eligible
attempts and expired deletion fences. The command avoids live writers and
preserves committed originals. Use it after upgrading to dispose of expired
staging created before expiry deliveries were introduced. A deletion fence
keeps only the case UUID and deletion time, long enough to stop earlier
attempts from recreating the case.
The worker processes transfers on the analysis queue and handles staging cleanup
on the default queue. A package already downloaded remains
decryptable with its recovery code after server cleanup.

## Database backup and restoration

### Backup contents

Keep coordinated database, private-file, and Redis broker backups encrypted
off-host. Record the application revision, PostgreSQL and Redis versions, and
private storage roots with the snapshot. PostgreSQL holds accounts, case and
evidence metadata, captured text, and private task arguments and results.
With default Compose storage, `app_data` holds originals and derived files,
and `redis_data` holds Celery messages already published to the broker.
If the installation has used the default request audit, PostgreSQL also
holds its history and deletion markers. Private request bodies stay on
`app_data` even after capture is turned off.
Include any dedicated audit database or body mount in the same backup. Preserve
the fingerprint key and version in the secret backup. Keep a recoverable copy
of the deletion ledger through the most recent confirmed deletion.

### Capture a matching backup

Use these commands when all private evidence for the database is under the
Compose `app_data` volume. If the database also uses host media, other mounts,
or external storage, coordinate an archive of every such root during the same
write outage and verify it before marking the snapshot complete. Stop any
additional writers, including host web and worker processes, before capturing
the snapshot.

Run from the active local Compose checkout. Stop web writes, let workers
finish their active tasks, then stop Redis. Each attempt uses a new owner-only
directory. For an earlier release, follow that release's backup procedure.

```sh
(
  set -eu
  umask 077
  snapshot=$(mktemp -d "$HOME/pandect-backup.XXXXXXXX")
  printf 'Snapshot directory: %s\n' "$snapshot"

  docker compose stop web
  docker compose stop --timeout -1 worker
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
web. For this filesystem restore drill, use a separate owner-only environment
file. Generate it in an isolated checkout using [local setup](development.md#first-run)
and stop before `make run`. Set `recovery_env` below to that file's absolute
path. Keep the fresh secrets, set `PANDECT_ALLOW_SIGNUPS=false` and
`PANDECT_AIRGAP=true`, leave provider credentials blank and keep request
capture off. Set `PANDECT_WEB_PORT` to an unused loopback port such as
`18000`. Leave `PANDECT_PUBLIC_ORIGIN` unset so Compose uses that port for
account links. For a permanent recovery, preserve the
[request fingerprint key and version](request-activity.md#restore-request-history).
Clear production Django, PostgreSQL, Pandect, and Compose shell overrides. Use
a new project name with fresh volumes and its own isolated Redis service.
Run the following steps in the same shell so the recovery helper stays available.

```sh
snapshot=/absolute/path/to/completed-snapshot
recovery_env=/absolute/path/to/recovery-checkout/.env
recovery_project=pandect-recovery-$(date -u +%Y%m%d%H%M%S)

recovery() {
  POSTGRES_PORT=0 \
    docker compose -f compose.yaml --env-file "$recovery_env" -p "$recovery_project" "$@"
}

(
  set -eu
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
)
```

Keep web stopped after the archive restore. If the installation has request
history, follow [Restore request history](request-activity.md#restore-request-history)
to merge later deletions and reconcile the restored body volume. This applies to
paused capture and metadata-only histories too. Check the permissions on
the [local mail directory](#air-gap-mode) before starting web. Once recovery
succeeds, start web and confirm its loopback port.

```sh
recovery up -d --wait web && recovery port web 8000
```

Redis and workers remain stopped during verification. Verify records and original
checksums. On failure, inspect the isolated project and retry in a fresh one.
Retain the original project and volumes until recovery is qualified. To stop
recovery, run `recovery stop` in the same shell.

Before enabling workers or resuming use, inspect queued and running tasks for
possible repeated external effects. Review the [air-gap setting](#air-gap-mode)
and restore the intended service settings on web and workers together. Follow
[dispatch recovery](background-tasks.md#recover-dispatch-to-redis)
for work saved during the outage and run the worker diagnostic after startup.
External storage needs coordinated snapshots, restoration, and preserved storage
keys. See [evidence lifecycle and cleanup recovery](evidence.md#private-storage-and-deletion).

## Upgrades and hosted deployment

For self-hosted upgrades or hosted maintenance, [capture a matching
backup](#capture-a-matching-backup) and leave writers stopped until migration
and verification finish. Routine hosted releases use [automatic
migrations](#hosted-migrations) when the replacement worker starts. If the old
Compose project has separate `proxy` and `events` services, stop them with the
old Compose file so web can bind the loopback port. On hosted upgrades, route
`/events/` to the web Application. When planning maintenance, inspect
`migrate --plan` and the migration files for schema locks, retained-data
backfills, and rollback constraints. Catalogue backfills use saved results
and can take longer with more findings. For an interrupted concurrent index
build, check whether an invalid index remains before retrying. Earlier
application images may be incompatible after a migration. If reversing the
full migration plan would remove retained data or cannot be done safely,
qualify restoration from the matching backup in a separate environment.
For rollback to a worker that predates the case controls, cancel queued
external work or block outbound analysis before starting that worker.

Before applying `geo.0015_attempt_progress` and `phone.0033_attempt_progress`,
drain older workers. Connect replacement workers directly to PostgreSQL or
use session pooling. See [interrupted imports and trips](background-tasks.md#interrupted-imports-and-trips)
for the connection requirement and recovery of older running attempts.

Before applying `cases.0020_search_rebuild` and `core.0067_search_delivery`,
drain incompatible search deliveries and stop the old workers. Keep direct
search disabled while qualifying the new workers. These migrations preserve
legacy search receipts and the original media backend. Do not start an old
worker against the new outbox. Use the paired backup for a rollback that would
otherwise lose deletion holds or pending cleanup records.

Allow space and time for the concurrent trigram builds in
`core.0068_exact_search_trigrams`. They use PostgreSQL 18 Unicode case folding.
A retry reuses completed indexes and checks their definitions and validity.
If it reports an invalid or conflicting index, inspect that index before
rebuilding it. The `cases.0021_search_activity` triggers invalidate stale search
pages on changes to notes, places, trips, message context and extraction
failures. The bounded
`core.0069_report_suggestion_search` backfill restores searchable projections
for saved report suggestions and preserves existing rows.

`core.0070_merge_search` joins this history with
`core.0067_hosted_search_source_availability`, which records when the worker
can no longer verify a previously indexed source. Review `migrate --plan`
and run the normal upgrade from either history. Keep both `0067` migrations
under their full names. Django runs the missing operations before the empty
merge migration. Verify availability and delivery records before restarting
indexing. Follow the
[search qualification and rollback guide](cloudflare-search.md#upgrade-qualification-and-rollback)
before activating direct uploads.

Use the [Celery queue cutover](#celery-queue-cutover) when upgrading a release
that uses the PostgreSQL task queue. For a release that already uses Celery with
a separate publisher, follow [direct dispatch cutover](#switch-to-direct-task-dispatch).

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
search data and initially disables external processing for those cases.
The later [external services migration](../cases/migrations/0019_case_external_services.py)
preserves existing switch values and enables the default for new cases.
Verify the retained evidence, findings, reviews and saved chat citations
before the owner reviews the destinations and enables external services.
For rollback, restore the same paired backup with the previous app and database images. If other
applications share the vector extension, keep a compatible database image or
move those applications before switching to the standard image. For an older
pre-release schema, follow the [fresh baseline](architecture.md#primary-keys-and-the-initial-schema).

After reviewing dependency and runtime compatibility, apply migrations from
the updated Compose checkout with writers still stopped.

```sh
docker compose build
docker compose up -d --wait db
docker compose run --rm --no-deps -T web python manage.py migrate --noinput
```

Verify the migrated inventory and original checksums. With Redis ready, queue
release-time discovery of enabled message lead scans before resuming work:

```sh
docker compose up -d --wait redis
docker compose run --rm --no-deps -T web python manage.py queue_message_lead_scans
docker compose up --no-build --wait
```

Check worker execution after startup.

Gunicorn serves the application; WhiteNoise serves build-collected public assets.
Rebuild after template/static changes and deploy matching templates/hashed-asset
manifests. Host production installs need `python manage.py collectstatic --noinput`
before serving. Never publish private evidence through a proxy or public bucket.

`compose.yaml` is for local development. Use the [Dokploy recipe](#first-dokploy-deployment)
for hosting. Other hosts need HTTPS, allowed hosts, secure secrets, SMTP, matching
`PANDECT_PUBLIC_ORIGIN`, private persistent storage and Redis, and coordinated
backups. Apply migrations before starting web and workers. Debug
defaults off, requiring HTTPS session and CSRF cookies. Run
`python manage.py check --deploy` with actual configuration and resolve findings.
Trust proxy headers only behind a controlled proxy.

## Air-gap mode

Stop web and workers, set `PANDECT_AIRGAP=true` for all of them, then start
them with the same configuration. It blocks optional external services for every case,
including provider cleanup calls and browser map tiles. Case settings still
record the owner's preference for use when the installation is back online.
Use filesystem media in this mode. For an installation using R2, move the
existing media to private local storage before switching the backend.

Account mail is written to the `mail` directory beside the configured media
directory. Provision it on persistent storage with owner-only access before
starting web. Use local PostgreSQL, Redis, and any private geographic services.
Use network egress controls for a physical air gap and to stop exchanges that
have already started. The application cannot recall data previously sent.

## Private Cloudflare R2 media storage

Pandect can store original media under `evidence/` in a private R2 bucket.
[Case search](cloudflare-search.md) uploads derived text directly to Cloudflare
AI Search and requires no staging bucket or S3 credentials.
Keep the media bucket private with its `r2.dev` URL disabled and
no public bucket domain. Create a Cloudflare R2
[account API token](https://developers.cloudflare.com/r2/api/tokens/) with
**Object Read & Write** scoped to the media bucket. Set these values in both web
and worker. In Dokploy, the Applications can reference shared values from the
Project Environment using `${{project.VARIABLE_NAME}}`.

| Variable | Value |
| --- | --- |
| `PANDECT_MEDIA_BACKEND` | Backend for original media. Defaults to `filesystem`. Select `r2` on both applications after the media cutover. |
| `PANDECT_R2_ACCOUNT_ID` | Cloudflare account ID for the bucket's default S3 jurisdiction. |
| `PANDECT_R2_BUCKET` | Private bucket name, such as `openpandect`. |
| `PANDECT_R2_ACCESS_KEY_ID` | R2 S3 Access Key ID. |
| `PANDECT_R2_SECRET_ACCESS_KEY` | R2 S3 Secret Access Key. |

Direct indexing starts off. Set `PANDECT_CLOUDFLARE_SEARCH_DIRECT_ENABLED=true`
on web and workers only after synthetic qualification and separate approval.
Drain older workers before changing the route. Leave prior search instances, staging prefixes,
receipts and original media intact during verification. Review legacy search
copies separately and obtain specific authorization before any live removal.
The former `PANDECT_CLOUDFLARE_SEARCH_R2_TOKEN_ID` is no longer read. Keep all
credentials needed by the active media backend.

[Passage ranking](cloudflare-search.md#passage-ranking) is an optional
Workers AI transfer. Keep
`PANDECT_CLOUDFLARE_SEARCH_PASSAGE_RANKING=false` until the route,
retention, privacy and usage limits have been qualified. The comparison
can now send verified excerpts from any searchable material in the case.
The earlier `PANDECT_CLOUDFLARE_SEARCH_QUESTION_RANKING` flag has no effect.
Set the new flag consistently on web and workers. Changing the comparison
route or scope requires resubmitting interrupted Chat turns. The private
index remains intact.

Pandect uses the account's HTTPS R2 S3 endpoint. It creates short-lived signed
GET URLs for server-side reads and continues checking case access on every
browser download, preview, and playback request. Original downloads stream
directly, with up to four active downloads per web process and one per account.
Shared minute budgets limit bytes requested, and HEAD uses retained metadata.
Keep signed URLs and storage credentials out of logs. Reserve private temporary
disk space for seekable media reads such as previews, up to the per-file limit
per concurrent read. The database, public static assets and Redis retain their
own storage. Encrypted case transfer requires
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
into the delivery table with their original IDs, queue names, priorities and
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
`production` environment after completing the maintenance preparation.
Keep the previous web and worker offline while the replacement worker applies
the [hosted migrations](#hosted-migrations). Once Redis and the application
are available, run `python manage.py resend_task_deliveries --unpublished` in
the new application environment to submit the migrated deliveries. Verify both
queues and the retained evidence before reopening traffic.
Keep the archive for recovery. To roll back to the older release, restore the
matching pre-cutover database and evidence backup with the previous images.

## Switch to direct task dispatch

When upgrading from a release with a publisher, capture a matching backup using
that release's instructions. Keep web and other processes that submit work
quiesced after the backup. In Dokploy, the old worker Application runs both
Celery and the publisher. In Compose, use the old configuration to remove the
stopped publisher container and remove its service from any local overrides.

```sh
docker compose rm -f task-publisher
```

Deploy matching web and worker images with the same private Redis URL. Preserve
the broker and its queues. New workers accept previously submitted messages,
including those using `pandect.execute`. Run
`python manage.py resend_task_deliveries --unpublished` in the new web
environment to submit any remaining unsent deliveries, including scheduled
ones. Verify both queues before reopening traffic. For rollback to a worker
that predates named deliveries, quiesce the new web and drain named messages
with the new workers before starting the older app, workers, and publisher.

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
   support other deployment requirements. Set the same `PANDECT_CELERY_BROKER_URL`
   in web and worker to the private Redis endpoint and logical database.
   Store broker credentials as runtime secrets. Use authenticated Redis and
   configure certificate verification when connecting with TLS. Give the worker's
   PostgreSQL role permission to apply migrations to the production database.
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
6. Set up the [GitHub production environment](#continuous-deployment). CD
   starts the singleton worker from the staged image. The worker applies
   [migrations](#hosted-migrations) before accepting jobs. Once Celery consumes
   both queues, it emits
   `PANDECT_WORKER_READY <APP_COMMIT_SHA> default,analysis container=<12-hex-ID>`.
   Keep Docker's default worker hostname so CD can match the marker to the
   running Swarm task's container before rolling out web. Confirm the running
   tasks use the expected image digest and check `/health/` and `/events/health/`
   through the public route. The latter becomes ready once the web process
   subscribes to PostgreSQL notifications.

Each ASGI web worker maintains one PostgreSQL LISTEN connection and admits up to
64 simultaneous case streams, up to four per account and sixteen per case.
Excess connections and interrupted streams fall back to the activity endpoint.
If investigators see delayed updates, check
`/events/health/`, then confirm the proxy flushes event responses and forwards
the session cookie on the same origin. Event delivery uses normal case access.

Disable native push autodeployment so GitHub CD owns activation after CI.
Application releases preserve the independently provisioned database and broker.
Run the first [Celery cutover](#celery-queue-cutover) or the
[direct dispatch cutover](#switch-to-direct-task-dispatch) in maintenance,
depending on the previous release.

Closed registration blocks new invitees from registering. Configure SMTP
before account verification, password resets or invitations. When enabling
[model processing](analysis.md#external-ai-configuration), give web and worker
matching provider settings.

Set `DJANGO_TRUST_PROXY_HEADERS=true` only where the controlled ingress supplies
`X-Forwarded-Proto`. The example enables it and sets one-day HSTS. Django emits
HSTS on requests it sees as secure. `DJANGO_SECURE_SSL_REDIRECT` defaults off
because the edge redirects. Verify redirects, HSTS and sign-in CSRF on the
actual domain.

`PANDECT_TRUSTED_PROXY_COUNT=0` uses the connected address for allauth rate
limits and request-body admission. Set a hop count only for a fixed, trusted
chain that supplies genuine client addresses and blocks direct origin access.
Test distinct clients and forged forwarding headers. Authentication rate limits
share Django's PostgreSQL
cache, created by normal account migrations. The pinned allauth version merges
Pandect's extra actions into its default authentication limits. Staff, model
permissions and current case access govern administration.

After activation, run in the deployed web Application terminal:

```sh
cd /app
python manage.py check --deploy
python manage.py check_task_worker --timeout 30
python manage.py check_task_worker --queue-name analysis --timeout 30
```

`/health/` returns a coarse PostgreSQL readiness status. Use worker probes for
release verification and `check_task_worker --status` for read-only inspection.
Verify running-task digests/commit, marketing pages (`/`, `/evidence/`,
`/trust/`, `/roadmap/`), the `/product/` redirect, static assets, and
closed signup on the live deployment.

Stop web writes, drain the worker, then stop the broker
and capture the managed PostgreSQL, evidence, and Redis data as one snapshot.
Retain private off-host copies. Preserve resource identities, volume names,
server, and placement across redeploys. Use the managed resources' own backup
and restore commands. Restore with the matching application revision.

### Hosted migrations

Dokploy stops the previous singleton worker before starting its replacement.
The replacement checks Redis, runs `python manage.py migrate --noinput` against
PostgreSQL, queues message lead scans, and starts Celery. CD waits for the
replacement worker's readiness before deploying web. Routine releases apply
migrations during this startup sequence. Self-hosted upgrades use the
[explicit migration procedure](#upgrades-and-hosted-deployment).

The previous web release can continue serving while the worker applies
migrations. Keep migrations compatible with that version. Add schema before
switching code to it, and remove old schema in a later release after all
writers have stopped using it. For an incompatible change or a migration that
needs extended locks, prepare the [coordinated backup](#capture-a-matching-backup)
and quiesce writers before merging the change to `main`.

If a migration fails, worker startup exits before Celery starts and CD stops
before deploying web. Inspect the matching Dokploy worker deployment and logs
before retrying. Earlier migrations in the plan may have committed. If CD times
out, check whether the worker is still applying migrations before rerunning the
failed deploy job.

### Continuous deployment

The [CD workflow](../.github/workflows/cd.yml) accepts successful CI runs
from upstream `main` pushes. Its secret-free preflight verifies the triggering
CI attempt and its tested commit before selecting a version. The
[CI classification](validation.md#ci-classification-and-the-merge-gate) compares
against the last verified production rollout. A push containing only
documentation can still release earlier application changes in that range.

For an eligible Django release, native Linux AMD64 and ARM64 builds publish
`build-<CD run ID>-<attempt>-amd64` and `build-<CD run ID>-<attempt>-arm64`.
CD combines their immutable digests under `build-<CD run ID>-<attempt>`,
verifies both platforms and records the index digest.
Both Applications run that digest. Versions and source commits are embedded
in the image and OCI labels. Deployment verifies the expected digest against
Dokploy task state. Local builds default to version `dev`, and use `unknown` when
no source commit is supplied.

Staging, digest verification, and release promotion use the Ubuntu runner's
preinstalled `docker buildx imagetools` to work with registry manifests.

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
Before changing either service, CD checks that the IDs resolve to the native
Docker Applications named `worker` and `web`, with distinct services in the same
environment and placement. Both Applications must be idle. The worker replica
count and any custom worker Swarm mode must allow only one worker. Finish
scaling down a multi-replica worker before starting CD so all other slots have
stopped before the replacement applies migrations.
The helper checks each Application again immediately before updating it.

CD queues releases without cancelling active ones. Commit ancestry guards
prevent an older source from replacing a newer attempted rollout. Confirm the
[database baseline](architecture.md#primary-keys-and-the-initial-schema) and
provision private Redis before setting the `production` environment variable
`PANDECT_PRODUCTION_DATABASE_BASELINE=domain-apps-v1-celery`. Existing releases
using the PostgreSQL queue also require the [cutover preparation](#celery-queue-cutover).
The deployment helper checks this value before updating Dokploy. When replacing
the publisher, configure the private broker URL on web and worker before rollout
and follow the [direct dispatch cutover](#switch-to-direct-task-dispatch).

The helper records each rollout as an explicit GitHub deployment, tied to the
tested commit, image digest, CI and CD attempts, and candidate version. The newest record
informs future CI classification. It stays uncertain until both services pass
verification and the helper records success.

CD checks the staged version against published releases again before changing
either service. If another source consumed the version while this run waited,
use **Re-run all jobs** to allocate the next version and rebuild both images.
An already-published version of the same source skips activation.

The singleton worker updates stop-first and applies pending migrations before
starting Celery. CD verifies that the candidate supports the container-specific
readiness marker before updating either service. CD matches the marker to the
exact running container and requires its Swarm task to stay on the expected
image for 60 seconds before web updates start-first. CD checks web task
stability, the expected image digest, and both public readiness endpoints.
Run a worker probe per queue to verify queue execution. On a retry after web
failure, CD can reuse the independently verified worker when the previous
attempt matches the staged release and the same task still runs that exact
digest. The workflow summary reports worker and web timings.

Successful GitHub releases use consecutive `v1.N` versions beginning at `v1.0`.
After deployment, CD promotes the verified digest to the candidate version tag
and publishes a GitHub release pointing to the exact tested commit. Release
publication consumes the version number. Interrupted publication can leave
the promoted image in place. Inspect the current deployment, tag and release,
then use **Re-run failed jobs** for a failed publication after a successful
rollout. The release job verifies that the latest deployment record is the same
successful rollout before promotion and again before publication. A newer failed
or partial rollout also blocks an old publication retry. Historical jobs retain
their original workflow, so inspect the current rollout before retrying a job
created before this verification was added. Matching Git tags can be reused.
Conflicts, drafts and sequence gaps require operator review.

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

[Message HTML imports](analysis-communications.md#message-html-imports) and
[Instagram imports](analysis-communications.md#instagram-message-imports) send
source files and matched attachments in separate requests. Apply request
limits per file. Unpublished HTML attachments, Instagram JSON pages and
Instagram attachments share a staging pool. Each review can stage up to
16 GiB. The pool applies the same per-uploader, case and installation byte
and file-count limits as [retained files](evidence.md#creating-and-editing-records),
counted separately. Allow room for both copies until publication commits and
staged files are removed.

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
process admits up to eight public and sixteen private body requests at once.
The public pool allows two requests per client. The private pool allows four per
client and three per authenticated account. Public body reads allow five seconds
without progress and 30 seconds overall. Private reads allow fifteen seconds
without progress and 180 seconds overall. Budget
temporary disk for each concurrent authorized upload because
the raw multipart body and Django's parsed upload can coexist while the original
is saved. Private downloads stream in bounded chunks. Configure request size and
concurrency limits at ingress as well. Buffer public forms or enforce a short
body-progress deadline and per-client concurrency at the trusted edge.

Use the [vehicle CSV](vehicle-location-imports.md) and
[message CSV](analysis-communications.md#message-csv-imports) and
[call history](evidence.md#call-history-csv-import) guides for specialized intake limits and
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
invitation, password reset, and confirmation emails use that exact origin.
Invitations require verified recipient email and expire after seven days.
Delivery shares PostgreSQL-backed hourly budgets of 30 sends per owner or case,
10 per recipient, and 300 per installation, with a one-minute resend cooldown.
Case invitations stay pending when external services are off, including in
[air-gap mode](#air-gap-mode). After a delivery failure, check the case
switch, installation policy and mail settings before the owner resends. Sign-in resumes
valid invitations through a short-lived signed browser cookie or existing session.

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
links use `noreferrer`. External tile redirects use origin-only referrers. Do not
cache authenticated case material at a reverse proxy or CDN. Preserve
`config.privacy.PrivateAccessLogger` and the ASGI entry point when overriding
the Gunicorn command. The [application logs](#application-logs) use named routes.
Configure redaction of request targets and referrers at the ingress, CDN, and
log collector for these route families:

- `/invitations/<token>/`
- `/accounts/confirm-email/<key>/`
- `/accounts/password/reset/key/<uid>-<key>/`

Strip query strings from case search and suggestion URLs. Their `q` values
can contain names, identifiers and evidence text. For case map tile redirects,
omit the query string and the response `Location` header, which include the
viewed tile coordinates. Keep evidence bodies, passwords, cookies and bearer
tokens out of ingress, console and collector logs.

The optional [request audit](request-activity.md) retains bodies, request targets
and headers in its own private storage. Known credentials receive keyed
fingerprints, and password fields are redacted. Superusers can inspect and delete
requests across the installation. Follow the guide to configure capture, alert
on gaps, and recover deleted-record markers before reopening a restored history.

Reference: [Django deployment checklist](https://docs.djangoproject.com/en/6.1/howto/deployment/checklist/).
