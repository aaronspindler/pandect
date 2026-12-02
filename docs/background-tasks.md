# Background workers

Celery workers consume jobs from Redis. Pandect records the delivery with the
domain write in PostgreSQL, then a separate publisher hands the committed job to
Redis. Redis messages carry only delivery UUIDs. Case permissions, progress and
recovery remain in Pandect's domain workflows. Development uses the same setup.

Celery uses the queued operation's task path as its type, for example
`core.analysis.tasks.process_analysis` or `core.evidence_chat.tasks.process_chat_turn`.
Existing broker messages published as `pandect.execute` can still run.

| Queue | Work |
| --- | --- |
| `default` | Preparation and follow-up scheduling, deterministic checks, imports, Case Chat and hosted search |
| `analysis` | New analysis runs that use a configured inference or geographic service, daily conversation reports, and Sherlock scans |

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
final publication. The queue receives only the attempt ID. The worker checks
current access and uses the shared private filesystem to exclude other writers
and cleanup. A stopped delivery can be retried from its status page. Retries
use a new write generation and check the committed receipt before redoing
publication. See [case transfer setup and cleanup](operations.md#case-transfer).

Automatic analysis and **Reprocess evidence** retain a `CaseAnalysisBatch` with
exact source/import membership or reviewed evidence types and eligible AI routes.
Each continuation commits its cursor and next task together, rechecking edit
access, execution settings and approval. Failed methods leave other results
intact. Preparation records up to 100 source or method errors.

**Message lead scan** prepares the message lead check with a retained cursor.
Release discovery covers cases with the dedicated message-lead destination
approval. Later approvals and new messages wake the case scan. After a
successful preparation, individual analysis runs may still be pending or running.
Open the batch in **Processing** to inspect progress, skipped inputs, failures
and the saved findings. See [automatic message leads](analysis-communications.md#automatic-message-leads).

Conversation grouping publishes a revision only after its source count and
checksums match the reviewed originals. A changed pair needs fresh grouping,
while other pairs and earlier publications stay available. **Summarize missing
instances** retains the reviewed groups and route. Preparation queues at most
ten instances at a time and uses bounded message ranges for long sessions.
See [communication analysis](analysis-communications.md).

Daily conversation analysis starts when the owner enables automatic daily
reports, selects a reporting timezone and approves the text destination. The queue prepares up to 16 days per
step and keeps up to two day deliveries in flight per case. A continuation
resumes the history scan. Imports and evidence changes trigger reconciliation
of changed pairs. Before each request and again before publication, the worker
checks current case access, the approved route, and the source revision.
Interrupted deliveries expire after two hours. **Processing** shows pending and
running reports, current failures, and completed report history. Open the
reported pair and date to see its counts and analysis. Owners and editors can
retry a failed day in [Daily breakdown](evidence.md#daily-breakdown).

## Investigator progress and completed imports

**Processing** shows case-wide work totals that include earlier attempts. A
preparation batch and each of its checks count separately. Trip preparation and
address lookup count as one generation. Cancelled and superseded work remains
in history outside the four totals.

- **Pending** includes queued jobs, unresolved trip address checks, and imports
  that need preparation or review. Repeated observations sharing one address
  check count together.
  Preparation batches and search indexing can also be doing work under their
  stored queued state.
- **Processing** shows work with a running state and available progress.
- **Completed** includes checks with partial results, no findings, insufficient
  evidence, or unsupported input. **Checks queued** means preparation finished
  and individual checks or follow-ups may still be running.
- **Failed** shows current failures and recovery options where available.
  Failed history also includes earlier and acknowledged attempts.

See the [Processing workflow](interface-design.md#processing-and-refresh) for
the investigator's view.

Owners and editors can **Review failed checks** and **Retry eligible failed
checks** across the case. The retry skips acknowledged failures and checks with
a newer attempt. It revalidates access, sources and approval, uses current
settings for the original processing backend, and reports reviewed, queued and
unavailable checks. Retries and follow-ups retain the parent batch even when
another editor retries.

Processing offers trip and address recovery for the current attempt. During
active work, **Recovery options** keeps the recovery action beside progress.
Recovering a running attempt requires confirmation that the prior worker
stopped. If the attempt or source revision changes, reopen Processing and
review the current status before retrying.

Vehicle and message CSV publication queues analysis for newly published rows.
Preview, excluded and reused rows start no analysis batch. Vehicle trip
preparation runs independently. Call history publication rechecks edit access,
source integrity, people and overlap candidates before committing calls. Changed
overlaps return the import to review. Recover running imports only after the
original worker has stopped. See [vehicle CSV imports](vehicle-location-imports.md)
and [call history CSV imports](evidence.md#call-history-csv-import).

Screenshot preparation checks the case's vision approval before each image
request. Images with published reviews reuse those reviews. Processing links to
pending decisions and offers a retry when preparation stops. Approving a set of
ready messages queues analysis for the messages saved in that approval. If a
screenshot is deleted, queued checks can still prepare surviving messages from
their retained provenance. See
[message screenshot imports](analysis-communications.md#message-screenshot-imports).

## Evidence chat recovery

A queue delivery advances a turn in the Cloudflare investigation Worker. Django
rechecks case access, the owner's approval revision, cutoff and remaining
budget for each operation and saves the reply in Pandect. Retry from the
affected reply. See [Case Chat recovery](cloudflare-agent.md#investigation-and-recovery)
for interrupted deliveries.

## Hosted search indexing

Enabling external AI queues work after the owner decision commits. Pandect
provisions the private case instance, syncs bounded passages and records coverage.
Archiving and deletion invalidate local retrieval immediately. Disabling AI fences
the active revision and queues remote cleanup. Recovery uses the durable instance
record even after case deletion. See [hosted search](cloudflare-search.md).

## Saved vehicle trips

Source changes invalidate saved trip generations and queue successors for
authorized editors. Each task stages up to 500 observations with its cursor and
continuation. It rechecks access, retained inputs and revision. Only complete,
current generations publish. Use **Prepare trips** to initialize trips for
existing evidence. Running-work recovery requires confirmation the old worker
stopped. Complete-inventory deletion includes dependent generations. A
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
docker compose logs --tail 100 redis task-publisher worker
```

The Compose worker shares web's image, configuration and private volume. The
publisher starts after Redis and the migrated web service are healthy.
Web can start and accept new work while Redis is unavailable. The publisher
sends that work when the broker is reachable.
[`make run`](development.md#first-run) drains active tasks before restarting.
A regular `docker compose stop` gives the worker 15 minutes to finish its
active tasks. The hosted worker Application starts a publisher and one Celery
worker for both queues after migrations. See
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

Status distinguishes eligible jobs awaiting their first publish from those sent
to Redis. It also reports scheduled jobs, running jobs, recent failures and job
ages. Use queue age alongside domain outcomes when tuning concurrency.
For host development, run these commands through the
[host Django environment](development.md#run-python-on-the-host).

### Local Flower dashboard

After `make run`, start the optional monitor:

```sh
docker compose --profile monitoring up -d --wait flower
```

Open [Flower](http://127.0.0.1:5555/tasks) and use **Tasks** to filter by type
or state. **Workers** shows worker health and activity. Set `PANDECT_FLOWER_PORT`
in `.env` if the default port is in use. Keep Flower on loopback for trusted
local operators. The dashboard is read-only and shows worker and delivery
metadata. Pandect keeps domain arguments and results in PostgreSQL.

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

Task states are `READY`, `RUNNING`, `SUCCESSFUL` and `FAILED`. An unstarted
`READY` delivery has a `published_at` timestamp after the relay sends it.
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

Private worker logs contain task IDs, paths and status. Failed analysis also logs
its run UUID, known operation, safe error code, execution stage, exception class,
and at most eight application code locations (module, function and line number).
Model validation adds a fixed category for input size, result structure,
suggestion citations, citation structure, citation source, required quotation
offset, or quotation mismatch. Logs exclude exception messages, source lines,
local variables, evidence text and model responses. PostgreSQL retains private
arguments and small operational results. Protect the database and its backups.

Compare a saved analysis outcome with its ten most recent deliveries:

```sh
docker compose exec web python manage.py check_task_worker --analysis-run RUN_UUID
```

This read-only diagnostic shows the outcome and safe error code. A successful
delivery can accompany a failed analysis. `GatewayRequest` records status,
byte counts and token usage. For a generic `processing_failed` after a
completed request, inspect the safe analysis log for validation or publication
errors. External retries require current case-owner approval.

The publisher retries broker outages. Celery acknowledges jobs after execution
and can redeliver when the worker disappears. A claim on the delivery UUID allows
only one attempt to start. Crashes can leave `RUNNING` jobs with effects already
completed. Confirm the original worker stopped, review effects and follow the
operation-specific recovery before retrying. Failed and interrupted delivery
records remain inspectable. See [hosted search indexing](#hosted-search-indexing)
for its retry schedule.

Exhausted database retries mark an unclaimed delivery failed when PostgreSQL is
available to record the outcome. After a lost broker or prolonged database
outage, an operator can request publication for an individual delivery still
marked `READY`:

```sh
docker compose exec web python manage.py publish_task_deliveries --republish DELIVERY_UUID
```

The publisher sends the same UUID. If both copies arrive, the claim prevents a
second attempt from starting.

Review pruning with a dry run. These commands remove successful deliveries at
least 14 days old and failed deliveries at least 30 days old. Without
`--queue-name`, the command covers both queues.

```sh
docker compose exec web python manage.py prune_task_deliveries --dry-run
docker compose exec web python manage.py prune_task_deliveries
```

Housekeeping is unscheduled and removes only finished results. Review queued/running
rows deliberately. Case-scoped evidence provenance/history outlive operational rows.

## Adding a future task

Define module-level tasks with `core.task_delivery.task` in the owning app's
task module and add new modules to the dispatch allowlist. Pass JSON-compatible
IDs and reload records. Return small operational results. Drain or migrate
queued work before changing task paths or argument shapes.

Enqueue within the domain transaction when the write and its dispatch must
commit together. The publisher sends committed deliveries when eligible. A
future `run_after` stays in the outbox until due.

Workers recheck case/role access, same-case references and revocation.
Bound resources, preserve originals and provenance, sanitize errors, make
effects idempotent, and publish atomically. Domain workflows own progress and
recovery. See [validation](validation.md) for separate-process checks.

[Celery's Redis broker documentation](https://docs.celeryq.dev/en/stable/getting-started/backends-and-brokers/redis.html)
