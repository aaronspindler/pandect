# Background workers

Celery workers consume jobs from Redis. Pandect records the delivery with the
domain write in PostgreSQL. After commit, the process that queued the job sends
it directly to Redis. Messages carry only delivery UUIDs. Case permissions,
progress and recovery remain in Pandect's domain workflows. Development uses
the same setup.

Celery uses the queued operation's task path as its type, for example
`core.analysis.tasks.process_analysis` or `core.evidence_chat.tasks.process_chat_turn`.
Existing broker messages published as `pandect.execute` can still run.

| Queue | Work |
| --- | --- |
| `default` | Preparation and follow-up scheduling, deterministic checks, imports, weekly case digests, Evidence chat and hosted search |
| `analysis` | New analysis runs that use a configured inference or geographic service, daily conversation reports, Sherlock scans, case transfers, large case deletions, and large admin evidence deletions |

The local Compose `worker` consumes both queues with one Celery prefork pool.

Sherlock scans are queued from a person in the case. A worker checks current
edit access before and during the public requests and before publishing results.
The worker uses the pinned Sherlock release and bundled site catalogue. Sites on
the [pinned upstream false-positive exclusion list](https://github.com/sherlock-project/sherlock/blob/f69300dba9efb5597ccc04072d60874b2b75c472/false_positive_exclusions.txt)
appear as skipped. The scan retains the Sherlock version, catalogue fingerprint
and a status for each site. Investigators can open progress and results from
**Processing** or the person's scan history. Retry failed scans from their status
page. See [Sherlock scans](people.md#find-accounts-with-sherlock) for review and
coverage.

Case transfer uses private attempt rows for export, package verification, and
final publication. The delivery record holds the attempt ID. The worker checks
current access and uses the shared private filesystem to exclude other writers
and cleanup. A stopped delivery can be retried from its status page. Retries
use a new write generation and check the committed receipt before redoing
publication. See [case transfer setup and cleanup](operations.md#case-transfer).

Large case deletions run after the owner confirms. While the job is pending,
the owner can open its status from **All cases**. The worker rechecks the
owner's verified account, current deletion request and the signed inventory.
Changes stop the job and restore access for review. A queued request from an
older version without that signature also requires a fresh review. The worker
limits collection to 100,000 related rows and keeps the database deletion atomic.
Large case deletions share a single processing slot with case import
verification and publication. If the worker stops before confirming an
outcome, the status page offers recovery after 45 minutes. Cases above the
worker budget require operator assistance.

[Admin conversation deletion](evidence.md#django-admin) queues inventory
preparation and confirmed deletion separately. The status page shows the
review and reports completion or an interruption. After an interruption,
start a new review from a message in the conversation. The worker checks the
same case access and admin eligibility for both jobs. Confirmed deletion and
its completion record commit together. The worker expires each review after
24 hours.

Large [admin bulk evidence deletions](evidence.md#django-admin) queue the
confirmed selection. The worker rechecks current admin and case access, locks
the reviewed cases, and deletes the complete selection in one transaction when
the inventory still matches. The status page shows whether the work completed
or needs another review. A delivery that waits more than one hour to start
requires renewed confirmation.

Automatic analysis and **Run checks again** retain a `CaseAnalysisBatch` with
exact source/import membership or reviewed evidence types and eligible AI routes.
The submitted scope stays separate from the worker's source checkpoint.
Each continuation commits its cursor and next task together, rechecking edit
access, execution settings, and the case and installation policy. Failed methods leave other results
intact. Preparation records up to 100 source or method errors.
Reprocessing reads source identities first and measures retained material in
PostgreSQL. If several originals exceed the preparation budget together, the
next continuation resumes at the first one that did not fit. An oversized
individual source is listed as a preparation error. Methods prepared in the
same step reuse checked originals. Workers still reopen the exact retained
versions when executing each run.

The delivery claim for a preparation page commits with its checkpoint and
continuation. If a worker stops before commit, the delivery remains `READY`
for redelivery or [manual resend](#recover-dispatch-to-redis).

**Message lead scan** prepares the message lead check with a retained cursor.
Release discovery selects cases with **Automatically look for message leads**
and **External services** enabled. The worker also checks the installation
policy, case owner and configured model route. Settings changes and new
messages can wake the scan. After successful preparation, individual analysis
runs may still be pending or running.
Open the batch in **Processing** to inspect progress, skipped inputs, failures
and the saved findings. See [automatic message leads](analysis-communications.md#automatic-message-leads).

Conversation grouping publishes a revision only after its source count and
checksums match the reviewed originals. A changed pair needs fresh grouping,
while other pairs and earlier publications stay available. **Summarize missing
sessions** retains the reviewed groups and route. Preparation queues at most
ten sessions at a time and uses bounded message ranges for long sessions.
See [communication analysis](analysis-communications.md).

Daily conversation analysis needs a [reporting timezone and automatic daily
reports](cases.md#conversation-reporting-timezone), enabled external services
and a configured message-session model. The queue prepares up to 16 days per
step and keeps up to two day deliveries in flight per case. A continuation
resumes the history scan. Imports and evidence changes trigger reconciliation
of changed pairs. Before each request and again before publication, the worker
checks current case access, the configured route and the source revision.
Interrupted deliveries expire after two hours. **Processing** shows pending and
running reports, current failures, and completed report history. Open the
reported pair and date to see its counts and analysis. Owners and editors can
retry a failed day in [Daily breakdown](evidence.md#daily-breakdown).

## Weekly case digests

[Opt-in](cases.md#weekly-case-digests) schedules one `default` delivery per
active subscription. The [worker](../cases/digests.py) receives a subscription
ID and window start through the existing PostgreSQL dispatch. Redis carries
the delivery UUID and [defers longer waits](#adding-a-future-task). Deploy
the updated worker before enabling offers.

The worker rechecks the active, verified owner and recipient, exact membership,
case and pending window before collection and again under the case lock before
publication. Each topic keeps up to 20 links and one extra reference to detect
overflow. The digest, cursor advance and next dispatch commit together. A
unique subscription and cutoff pair guards publication. A late worker catches
up one window per delivery. Stale deliveries for a closed window or a removed
subscription have no effect.

An interrupted transaction can be redelivered. A failed or stopped delivery
and a delay of more than an hour past the later of enqueue and cutoff offer
**Retry delivery** to the recipient in **Case digests**. Retry keeps the
original window. Check active accounts and verification, worker health and
[Redis publication](#recover-dispatch-to-redis) if the problem persists.
Digest delivery does not control or retry the underlying analysis.

## Investigator progress and completed imports

**Processing** shows case-wide work totals that include earlier attempts. A
preparation batch and each of its checks count separately. Trip preparation and
address lookup count as one generation. Cancelled and superseded work remains
in history outside the five totals.

- **Needs review** includes unresolved trip address checks and imports that
  need preparation or review. Repeated observations sharing one address
  check count together.
- **Waiting** includes queued jobs. Preparation batches and search indexing can
  also be doing work under their stored queued state.
- **Processing** shows work with a running state and available progress.
- **Finished** includes checks with partial results, no findings, insufficient
  evidence, or unsupported input. **Checks queued** means preparation finished
  and individual checks or follow-ups may still be running.
- **Failed** shows current failures and recovery options where available.
  Failed history also includes earlier and acknowledged attempts.

See the [Processing workflow](interface-design.md#processing-and-refresh) for
the investigator's view.

Owners and editors can **Review failed checks** and **Retry eligible failed
checks** across the case. The retry skips acknowledged failures and checks with
a newer attempt. It revalidates access and sources, uses the current settings
for the original processing backend, and reports reviewed, queued and
unavailable checks. Review the displayed destinations for eligible external
retries and their follow-up checks. New or changed destinations require a fresh
review before queueing. Retries and follow-ups retain the parent batch even
when another editor retries. An extraction retry can use only the follow-up
destinations covered by both the original batch and the retry review. A service
that comes back online later cannot expand that selection.

Use **Recovery options** beside a trip or address attempt, or **Check
interrupted processing** on a vehicle or call history import. Last progress
shows when Pandect recorded the claim or last completed chunk. **Check and
retry** leaves active work alone. If processing was interrupted, it queues a
replacement or returns changed choices for review. Checking an interrupted
third attempt records the failure and does not queue more work. If the
attempt or source revision changes, reopen the current status before retrying.
Pre-upgrade claims can require [operator review](#interrupted-imports-and-trips).

Vehicle and message CSV publication queues analysis for newly published rows.
Preview, excluded and reused rows start no analysis batch. Vehicle trip
preparation runs independently. Call history publication reloads and locks the
requester's account. It rechecks edit access, source integrity, people and
overlap candidates before committing calls. Changed
overlaps return the import to review. See [vehicle CSV imports](vehicle-location-imports.md)
and [call history CSV imports](evidence.md#call-history-csv-import).

Screenshot preparation checks external services and the selected vision route
before each image request. Images with published reviews reuse those reviews. Processing links to
pending decisions and offers a retry when preparation stops. Approving a set of
ready messages queues analysis for the messages saved in that approval. If a
screenshot is deleted, queued checks can still prepare surviving messages from
their retained provenance. See
[message screenshot imports](analysis-communications.md#message-screenshot-imports).

## Evidence chat recovery

A queue delivery advances a turn in the Cloudflare investigation Worker. Django
rechecks case access, the current route and case revision, cutoff and remaining
budget for each operation and saves the reply in Pandect. Retry from the
affected reply. See [Evidence chat recovery](cloudflare-agent.md#investigation-and-recovery)
for interrupted deliveries.

## Hosted search indexing

Enabling external services records delivery in the same transaction as the
owner's decision. The worker discovers eligible sources in bounded pages and
commits opaque passage keys before a direct Cloudflare upload. An empty case
needs no remote instance. Each delivery checks the current grant, destination
and instance identity. A repeated token cannot publish superseded work.

At startup a worker on the default queue schedules a paged check for enabled
cases without a current index. Five minutes later a recovery pass checks
queued indexes for abandoned delivery claims. It preserves scheduled retries,
skips locked indexes and verifies any uncertain upload by its original key.
This also applies after a plain worker restart. Neither pass runs while the
direct route is disabled or the installation is in air-gap mode.

Processing shows fully indexed sources, missing extractions, pending changes,
failed passages, removals and the last time a passage became usable. If work
remains pending for an hour without progress, inspect the oldest pending change
and the provider error before resuming. An uncertain upload is checked by exact
key, metadata and file contents before retry. Temporary throttling defers work.
An exhausted plan limit requires operator review before retrying.

Archiving and deletion invalidate local retrieval immediately. Disabling services
stops transfers and retains the index. Re-enabling reconciles it. An explicit
owner deletion creates a separate receipt scoped to the old instance. Cleanup
can outlive a case and completes only after Cloudflare confirms absence.
See [hosted search](cloudflare-search.md).

## Saved vehicle trips

Source changes invalidate saved trip generations and queue successors for
authorized editors. Each task stages up to 500 observations with its cursor and
continuation. It rechecks access, retained inputs and revision. Only complete,
current generations publish. Use **Prepare trips** to initialize trips for
existing evidence. Complete-inventory deletion includes dependent generations. A
superuser with viewer-only access can delete after review, and a case editor
then prepares the replacement.

Address lookups use separate continuations of up to 25 distinct addresses.
Trips remain available while lookup runs, and estimate changes refresh the map
without rebuilding trips. Finished private lookups can produce a trip address
assessment. With an eligible local address register, a clear local match after
an empty response can trigger one automatic retry. If the worker stops after
reserving this request, Processing reports the interrupted check under **Failed**.
An owner or editor can open the original lookup and run it again to start a new
attempt. See [trip rules](analysis-locations.md#automatic-vehicle-trips) and
[map lookups](maps.md#local-address-lookup).

## Startup and diagnostics

After [local setup](development.md#first-run), verify execution and inspect logs:

```sh
docker compose exec web python manage.py check_task_worker --timeout 30
docker compose exec web python manage.py check_task_worker --queue-name analysis --timeout 30
docker compose logs --tail 100 web redis worker
```

Follow Pandect's background activity from both processes:

```sh
docker compose logs --follow --tail 100 web worker
```

In Dokploy, open the **Logs** view for the web and worker Applications.
Search both streams for a `delivery_id` to follow one delivery, or for a
model UUID to follow the same record through retries and continuations.

The Compose worker shares web's image, configuration, private volume, and Redis
broker. Web can start and save new work while Redis is unavailable. Use
[dispatch recovery](#recover-dispatch-to-redis) once the broker is reachable.
[`make run`](development.md#first-run) drains active tasks before restarting.
A regular `docker compose stop` gives the worker 15 minutes to finish its
active tasks. The hosted worker Application starts one Celery worker for both
queues after migrations. See
[Dokploy deployment](operations.md#first-dokploy-deployment).

`check_task_worker` enqueues a probe in `default` unless `--queue-name` selects
another configured queue. It waits for the matching result and prints the task
UUID and `OK`. A failure, mismatch, database error or timeout exits nonzero.
The timeout defaults to 30 seconds. A timed-out probe stays in the task store
and can finish later.

`docker compose up --wait` checks HTTP/database readiness and whether the worker
container is running. Use the probes after startup or deployment to verify
queue execution. Each probe adds a delivery, so use the read-only status command
for inspecting queue pressure:

```sh
docker compose exec web python manage.py check_task_worker --status
```

Status distinguishes eligible jobs without a recorded submission from those
sent to Redis. It also reports scheduled jobs, running jobs, recent failures and
job ages. Use queue age alongside domain outcomes when tuning concurrency.
For host development, run these commands through the
[host Django environment](development.md#run-python-on-the-host).

### Local Flower dashboard

After `make run`, set a strong, unique `PANDECT_FLOWER_PASSWORD` in `.env` and
start the optional monitor:

```sh
docker compose --profile monitoring up -d --wait flower
```

Open [Flower](http://127.0.0.1:5555/tasks) and sign in as `pandect` with the
configured password. Use **Tasks** to filter by type
or state. **Workers** shows worker health and activity. Set `PANDECT_FLOWER_PORT`
in `.env` if the default port is in use. Keep Flower on loopback for trusted
local operators. The dashboard is read-only and shows worker and delivery
metadata. Pandect keeps domain arguments and results in PostgreSQL.
The readiness endpoint is available on loopback and the metrics endpoint is disabled.

Flower shows events it receives while running and keeps a bounded history in
memory. Restarting Flower clears that history. Scheduled and unpublished work
is tracked in PostgreSQL and can be inspected with `check_task_worker --status`.
Use Pandect's **Processing** page for case-scoped outcomes and recovery.

Stop the monitor with `docker compose --profile monitoring stop flower`.

### Local worker concurrency

The worker starts two child processes by default. Set a positive integer for
`PANDECT_CELERY_CONCURRENCY` in `.env` to change the number. Drain active tasks
before recreating the worker with the new setting:

```sh
docker compose stop --timeout -1 worker
docker compose up --wait --no-deps --no-build --pull never worker
```

Both queues draw from the same pool, so long analysis jobs can delay work on
`default`. More processes can increase concurrent calls to external services
and resource use on the host. Check queue age and request failures after
changing concurrency.

## Failure inspection and recovery

Task states are `READY`, `RUNNING`, `SUCCESSFUL` and `FAILED`. The
`published_at` timestamp records a confirmed send to Redis.
Operational UUIDs grant no case access. Processing exposes case-scoped domain
history. Delivery records are available to trusted operators through the CLI.

Inspect metadata in a trusted operator shell:

```sh
docker compose exec web python manage.py shell
```

```python
from core.task_delivery import TaskDelivery

list(
    TaskDelivery.objects.order_by("-enqueued_at").values(
        "id",
        "task_path",
        "queue_name",
        "status",
        "enqueued_at",
        "published_at",
        "started_at",
        "finished_at",
    )[:20]
)
```

Pandect's background records include a timestamp, severity, logger and process
ID. Delivery events record Redis publication, execution start and completion,
failures, deferrals, and retries. They include the delivery UUID and, where the
task declares one, the model and UUID in `target=ModelName/UUID`. For example, a
search for `target=AnalysisRun/RUN_UUID` finds deliveries and analysis progress
for the same run. `scheduled_for` shows when a scheduled delivery becomes
eligible. `queue_delay_ms` starts at the later of enqueue time and scheduled
eligibility. `elapsed_ms` measures delivery execution.

`event=completed` on a delivery means the task returned and saved its delivery
result. A domain record can report a failure, intermediate stage, or a later
completion. Analysis, Evidence chat, and hosted search log selected domain stages.
Case transfers, call history imports, daily reports, and Sherlock scans also log
saved outcomes. Failed analysis logs its run UUID, known operation, safe
error code, execution stage, exception class, and at most eight application
code locations (module, function and line number).
Model validation adds a fixed category for input size, result structure,
suggestion citations, citation structure, citation source, required quotation
offset, or quotation mismatch. These records use operational metadata and omit
raw exception messages, task arguments and results, evidence contents, and
provider payloads. PostgreSQL retains private arguments and small operational
results. Keep the logs, database and backups restricted to trusted operators.

Compare a saved analysis outcome with its ten most recent deliveries:

```sh
docker compose exec web python manage.py check_task_worker --analysis-run RUN_UUID
```

This read-only diagnostic shows the outcome and safe error code. A successful
delivery can accompany a failed analysis. `GatewayRequest` records status,
byte counts and token usage. For a generic `processing_failed` after a
completed request, inspect the safe analysis log for validation or publication
errors. External retries require configured routes and enabled external services.

Celery acknowledges jobs after execution and can redeliver when the worker
disappears. A claim on the delivery UUID allows only one attempt to start.
Crashes can leave `RUNNING` jobs with effects already completed. Confirm the
original worker stopped, review effects and follow the operation-specific
recovery before retrying. Failed and interrupted delivery records remain
inspectable. See [search recovery](cloudflare-search.md#indexing-and-recovery)
for the indexing retry schedule.

Exhausted database retries mark an unclaimed delivery failed when PostgreSQL is
available to record the outcome.

### Interrupted imports and trips

Vehicle CSV, call history, trip and trip address workers hold a PostgreSQL
session advisory lock for the exact attempt token across their transactions.
Use a direct database connection or PgBouncer in **session** pooling mode
for these workers. Transaction and statement pooling cannot retain this lock
across commits. Drain older workers before switching versions.

A recovery request locks the case and current row, checks the reviewed attempt
and tries to take the exclusive transaction lock. A busy claim prevents a
retry regardless of its age. If the database session has ended, rotating the
token prevents any resumed process from publishing. Standard authorization,
source, mapping and attempt checks still apply. Delivery history stays intact.

A running record with `progress_at` unset lacks a verifiable claim. For these
legacy attempts, first drain and stop all earlier workers, check the original
delivery and verify that the domain operation did not finish. If uncertain,
leave the record alone. In the trusted Django shell above, use the case UUID,
domain row UUID and original token from the reviewed delivery's two arguments.
Choose only the matching operation. This example closes a vehicle import
without dispatching work or altering its retained choices.

```python
from uuid import uuid4
from django.utils import timezone
from geo.models import VehicleLocationImport

scope = dict(case_id="CASE_UUID", pk="ROW_UUID", progress_at__isnull=True)
VehicleLocationImport.objects.filter(
    **scope,
    job_token="TOKEN_UUID",
    status="running",
    completed_at__isnull=True,
).update(
    job_token=uuid4(),
    status="failed",
    error_code="processing_failed",
    finished_at=timezone.now(),
)
```

For other operations, apply the same guarded update using the fields below.
Use the model from `phone.models` for calls and `geo.models` for trips.

| Operation | Additional filters on the same scope | Fields to update |
| --- | --- | --- |
| `CallHistoryImport` | `attempt_id` equals the reviewed token, `is_running=True` and exact status `preparing` or `publishing` | New `attempt_id`, `is_running=False`, `error="processing_failed"`, `updated_at=timezone.now()`, and the corresponding status `prepare_failed` or `publish_failed` |
| `VehicleTripGeneration` trips | `token` equals the reviewed token and `status="running"` | New `token`, `status="failed"`, `error_code="processing_failed"`, `finished_at=timezone.now()` |
| `VehicleTripGeneration` addresses | `token` equals the reviewed token, `status="complete"` and `geocode_status="running"` | New `token`, `geocode_status="failed"`, `geocode_error_code="preparation_failed"` |

Expect exactly one updated row. A zero count means the state no longer
matches. Reopen the current record and leave its attempt count intact.
After restarting matching workers, a verified case editor or owner can use
the normal retry if attempts remain.

### Recover dispatch to Redis

A broker outage can exhaust submission retries. A process can also stop after
the database commit and before sending the message. Both can leave committed
`READY` deliveries without a `published_at` timestamp. After restoring Redis,
use this command to resend them, including future deliveries.

```sh
docker compose exec web python manage.py resend_task_deliveries --unpublished
```

After a broker loses a message or a worker fails to defer a scheduled message,
review the delivery and resend its UUID if it is still `READY`. An abruptly
stopped worker can also leave an unstarted message reserved in Redis until
the visibility timeout expires. Once you confirm the worker stopped, resend
that delivery to avoid waiting.

```sh
docker compose exec web python manage.py resend_task_deliveries --delivery-id DELIVERY_UUID
```

The command sends the same UUID. If both copies arrive, the claim prevents a
second attempt from starting. Check [queue execution](#startup-and-diagnostics)
after recovery.

### Prune finished deliveries

Preview the number of eligible delivery records. The defaults cover successful
deliveries at least 14 days old and failed deliveries at least 30 days old.
Without `--queue-name`, the command covers both queues.

```sh
docker compose exec web python manage.py prune_task_deliveries --dry-run
```

After reviewing the count, remove the eligible records with the same filters.

```sh
docker compose exec web python manage.py prune_task_deliveries
```

Housekeeping is unscheduled and removes only finished results. Review queued/running
rows deliberately. Case-scoped evidence provenance/history outlive operational rows.

## Adding a future task

Define module-level tasks with `core.task_delivery.task` in the owning app's
task module and add new modules to the dispatch allowlist. Pass JSON-compatible
IDs and reload records. Return small operational results. Drain or migrate
queued work before changing task paths or argument shapes.

Use `@task(log_target=("ModelName", "parameter_name"))` when a task has a
primary model UUID. The logger validates and formats only that argument. Use
fixed stage and status codes for domain events. Never log evidence values or
delivery tokens.

Enqueue within the domain transaction when the write and its dispatch must
commit together. Django submits the delivery after commit. A future `run_after`
sets the earliest execution time with [Celery's ETA](https://docs.celeryq.dev/en/stable/userguide/calling.html#eta-and-countdown).
Each Redis message waits up to 24 hours. For a longer schedule, the worker
defers the message again until PostgreSQL shows the job is due. Redis uses a
25-hour visibility timeout to cover the wait and execution. Only workers
recover Redis task reservations. Workers hold reserved ETA messages in memory.
Review delay and volume before adding new scheduled work.

Workers recheck case/role access, same-case references and revocation.
Bound resources, preserve originals and provenance, sanitize errors, make
effects idempotent, and publish atomically. Analysis publication tracks newly
written files in the same cleanup scope as imported originals. A proven rollback
removes those files. An uncertain commit outcome retains them for recovery.
Domain workflows own progress and recovery. See [validation](validation.md) for
separate-process checks.

[Celery's Redis broker documentation](https://docs.celeryq.dev/en/stable/getting-started/backends-and-brokers/redis.html)
