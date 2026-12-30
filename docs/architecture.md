# Application foundation

Self-hosted and operator-hosted Pandect share one Django configuration and user
model, with deployment differences supplied by environment variables. The UI uses
Django templates, local CSS, locally served htmx, and focused JavaScript. See the
[documentation index](README.md) for domain workflows.

## Runtime decisions

Exact runtime versions belong to [`.python-version`](../.python-version),
[`mise.toml`](../mise.toml), [`pyproject.toml`](../pyproject.toml), and the resolved
[`uv.lock`](../uv.lock); container pins belong to the [Dockerfile](../Dockerfile)
and [Compose configuration](../compose.yaml). Stay on Python 3.14 until an upgrade
validates the full dependency stack on both CI architectures. uv manages this
non-packaged project with a committed cross-platform lockfile; run commands from
the checkout. Development and integration tests use PostgreSQL; Django's test
runner creates a separate test database.

Sources: [Django downloads](https://www.djangoproject.com/download/),
[Django's Python compatibility table](https://docs.djangoproject.com/en/6.1/faq/install/#what-python-version-can-i-use-with-django),
[Python releases](https://www.python.org/downloads/),
[uv project management](https://docs.astral.sh/uv/guides/projects/).

When upgrading Python, update `.python-version`, `requires-python`, `mise.toml`,
and the Docker base together, regenerate `uv.lock`, and validate both CI
architectures. Keep the mise, Docker, and CI uv pins within the project's
`required-version` range. Docker disables Python downloads, so an incompatible
base fails immediately.

Headless OpenCV provides bounded geometry for plate candidates and recognized
phone chat layouts. It runs in isolated file parsers with one thread and
OpenCL disabled. See [plate extraction](analysis-extraction.md#vehicle-plate-candidates)
and [message screenshot imports](analysis-communications.md#message-screenshot-imports).

The unprivileged Docker image installs locked dependencies and collects public
assets for WhiteNoise. The build context excludes local secrets and data. Web
and workers use the same image. Gunicorn runs `config.asgi:application` with
its native ASGI worker, serving Django and the case event stream on the same
origin. See [operations](operations.md#first-dokploy-deployment) for migration
order, health checks, and build identification.

PostgreSQL stores application data and task delivery records. After committing a
delivery, Django submits its UUID directly to Redis for Celery workers to consume.
See [background workers](background-tasks.md) for queue routing and recovery.

## Modules and identity

- `config/` contains settings, routes, readiness, and WSGI/ASGI entry points.
- `accounts/` owns the `AbstractUser` subclass and initial migration;
  `AUTH_USER_MODEL = "accounts.User"` is set before any initial migration.
- django-allauth supplies username/email sign-in, registration, mandatory email
  verification, password recovery, and sign-out under `/accounts/`.
  `accounts.verification` checks the saved verification state for product
  requests, upload and event gates, and background jobs.
- Django admin uses the same allauth sign-in flow and requires staff permissions.
  Authentication rate limits share Django's PostgreSQL cache. An accounts
  migration creates the upstream cache schema; it is not a Pandect domain model.
- `request_activity/` owns the optional [origin request audit](request-activity.md).
  One ASGI middleware covers Django and case event streams. Web workers write
  protected request starts and completions directly to PostgreSQL. By default
  history uses the installation's database and private body files live on its
  persistent data volume. Django superusers can inspect and delete requests.
- `cases/` owns the investigation boundary (`Case`), viewer/editor collaboration
  (`CaseMembership`), and UUID-keyed `CaseInvitation`. Ownership is separate from
  membership. `cases.permissions` supplies current case authorization to product
  views and can reload and verify an actor for background work. See
  [case workflows and permissions](cases.md).
- `/health/` checks database connectivity without returning secrets or case data.
- `core/` owns abstract evidence/file models, the evidence workspace, durable
  analysis runs and results, artifacts, shared source resolution, inference
  adapters, and job orchestration. The same Django app owns the `core.evidence`,
  `core.important`, `core.analysis`, `core.case_search`, `core.evidence_chat`
  and `core.working_sets` packages. `SavedSelection` keeps ordered references
  for [working sets](cases.md#working-sets). Only rows explicitly marked
  `working_set` are accessible through that workflow. Retired selections
  remain separate.
  Operational task records lack case authorization, so Core disables global
  queue administration.
- `text/`, `image/`, `audio/`, and `document/` own their concrete evidence models,
  forms, reader templates, administration, processing, and tests.
- `geo/` owns location/person-location/vehicle-location evidence, points of
  interest, maps, geocoding, geographic analysis, and vehicle-location CSV imports.
- `phone/` owns message and call evidence, call additions, communication
  context, call history CSV imports, message imports from CSV, HTML, Instagram
  and screenshots, conversation grouping, and communication analysis.
- `people/` and `vehicle/` own case-scoped person and vehicle records. These are
  investigator-maintained entities, not evidence subclasses. `socialmedia/` owns
  reported social accounts linked to people and the provenance of supplied
  [public material](evidence.md#public-profiles-and-posts). `video/` is a registered
  placeholder only.
- `marketing/` owns public routes, templates, styles, and tests. It shares small
  design primitives and brand assets with `ui/`, which owns the product shell,
  shared controls, and error templates. Use the shared pagination component for
  standard page links, including independently paginated sections. Cases,
  People, and Vehicles share linked rows and form actions. Cases, Images, and
  Findings use shared search controls, pagination, and empty states where they
  fit their layouts. Evidence and Findings share the compact search control.
  App templates supply record content, messages, and filter reset destinations.
  Pass normalized filters to pagination and return links. Every template and
  static asset lives in its owning app. Template `DIRS` and `STATICFILES_DIRS`
  are empty.

## Primary keys and the initial schema

Every concrete Pandect model uses an explicit, non-editable UUID primary key
with `default=uuid4`. Django/allauth internals and automatic join tables retain
upstream schemas. UUIDs do not replace case authorization.

The pre-release reorganization replaces Pandect's migration history with a fresh
baseline. Shared processing models use `core`; concrete models use domain app
labels. Old `evidence`, `analysis`, and `vehicles` labels, tables, permissions,
imports, and queued task paths are unsupported. `accounts.User` remains in its
initial migration. Upstream Django and allauth migrations are unchanged.

When moving from the pre-domain-app schema, use a new PostgreSQL database
and empty Redis broker. The baseline offers no in-place data conversion or
`--fake` migration path from that schema. Retain the old database and media
until an operator authorizes replacement or removal. For existing domain-app
databases, follow the [in-place upgrade procedure](operations.md#upgrades-and-hosted-deployment).

## Dependency boundaries

Domain models inherit from `core.models` and reference `cases.Case`. Core model,
form, storage, and parser contracts do not import domain registries. Explicit
registries compose domain models/forms/readers and processing callables at the
application layer; there is no plugin autodiscovery. Shared file cleanup runs
only after transaction commit, with receivers registered by the owning apps.

## Application services

Keep multi-step domain workflows in focused modules in the owning app. Views,
admin hooks, task functions, and management commands adapt requests, model
forms, queue payloads, or command arguments. They call the workflow and handle
rendering, redirects, and reporting. Services check current authorization when
they own a user-initiated mutation and keep locking, writes, and queue
publication together where the operation requires atomicity. Model constraints
and validation still protect individual records. Simple model form CRUD can
stay with its entry point.

| Workflow | Service owner |
| --- | --- |
| Case invitation issuance, delivery, and acceptance | `cases.invitations` |
| Case transfer authorization and worker recovery | `cases.transfer`, `cases.transfer_tasks` |
| Portable record capture, validation and publication | `cases.transfer_graph`, `cases.transfer_validation`, `cases.transfer_publication` |
| Case external services and hosted index lifecycle | `cases.external`, `cases.analysis_settings`, `core.case_search.lifecycle` |
| Product evidence intake, duplicate review, and shared archive transitions | `core.evidence.retention` |
| Evidence deletion planning and execution | `core.evidence.deletion`, with `deletion_sources`, `deletion_inventory` and `deletion_review` |
| Important marks and dated notes | `core.important.services` |
| Analysis submission, worker execution, and retry | `core.analysis.services`, `core.analysis.worker`, `core.analysis.retries` |
| Batch submission, preparation and checkpoints | `core.analysis.batch_submission`, `core.analysis.bulk`, `core.analysis.batch_progress` |
| Analysis input snapshots, source resolution, and result validation | `core.analysis.source_selection`, `core.analysis.source_resolution`, `core.analysis.result_validation` |
| [Reviewed graph selections](analysis.md#graph-handoffs) and version comparison | `core.analysis.graph_handoff`, `core.analysis.graph_manifest` |
| Sighting review and address estimate selection | `core.analysis.sightings`, `core.analysis.address_estimates` |
| Evidence chat submission, retry, and recovery | `core.evidence_chat.services` |
| Evidence chat delivery, saved progress, and exhaustive review | `core.evidence_chat.jobs`, `core.evidence_chat.checkpoints`, `core.evidence_chat.full_review` |
| Vehicle CSV retention, preparation, and publication | `geo.vehicle_import_jobs` |
| Plan comparison source review and submission | `geo.journey_claim_requests` |
| Call additions and conversation summary requests | `phone.call_attachments`, `phone.instance_summaries` |
| Call history CSV preparation and publication | `phone.call_history_jobs` |
| Message CSV and HTML intake and publication | `phone.imessage_imports`, `phone.message_import_publication` |
| Instagram thread review and publication | `phone.instagram_imports`, `phone.instagram_publication` |
| Screenshot message review and publication | `phone.screenshot_imports` |
| Evidence packet selection, preview and download | `core.evidence.packet` |
| Confirmed gaps and assignment history | `cases.follow_ups` with the local source picker in `core.evidence.packet` |
| Case brief drafts, reviewed revisions and offline disclosure | `cases.briefs` and `core.evidence.packet_output` |
| Writing samples, full-search requests and retained analysis | `text.analysis.writing_samples`, `text.writing_requests`, `text.analysis.writing_runs` |
| Text claim source review and quotation matching | `text.claim_comparison_requests` |

[Case routes](../cases/urls.py) cover the investigation lifecycle, transfers,
settings, collaboration and activity. `core.case_search.views` serves search
for one authorized case at a time. Evidence intake, workspace and record views
live in `core.evidence`.
The analysis URL configuration points to the adapters for submission,
reprocessing, saved runs, reports, and private outputs.
`core.analysis.submission_views` carries source selections and unfinished
field values as a draft during paging. `core.analysis.source_picker` loads the
visible page and resolves retained selections in groups. Only a submission
binds and validates the analysis form. `core.analysis.run_views` verifies the
retained inputs before opening a specialized reader or building the result with
`core.analysis.result_reader`. `ui.forms.SignedRevisionForm`
handles revision validation and retry tokens for records edited from a
saved version. People and vehicles share lists and signed edit handling in
`cases.records` and keep identity validation and deletion rules in each app.

The Processing view assembles the page and applies its history filters.
`core.analysis.processing_status` shares the current failure and review
criteria with Case overview. Case activity uses the same workload selectors.
The `processing` modules in `geo`, `phone`, `socialmedia`, and
`core.evidence_chat` select each workload and its previews. They share the
counting and preview helpers in `core.analysis.processing_sections`.

Keep queued task entry points importable while persisted deliveries can refer to
them. Submission references identify retries within the initiating account and
case. Analysis batches and vehicle imports use separate record IDs for links and
queued deliveries. See [upgrade and rollback](operations.md#upgrades-and-hosted-deployment)
for schema compatibility.

## Search and processing

`core.case_search.policy` checks access to the current index before interactive
and background searches. `core.case_search.notices` owns the messages readers see.
The shared case reader resolves eligible fields, provenance and source anchors
against PostgreSQL. Local literal search verifies original character offsets
and binds resumable counts to collection revisions. Collection filters and
exact matches remain available offline.

When enabled, Cloudflare AI Search ranks derived passages from one private
instance per case. PostgreSQL stores the source map, passage versions, opaque
item identities and durable delivery and cleanup work. Django verifies each
hit against current access, source revisions and archive state. Disabling
external services retains the remote index. Explicit removal fences that
instance against late deliveries.

The investigation Worker uses one Durable Object per Evidence chat turn to choose and
sequence tools. Django enforces the turn's cutoff, permissions, execution budget
and exact configured routes. It verifies citations against original passages and
publishes the supported answer with coverage limits. Saved answers and analysis
remain available after index retirement. See [search](cloudflare-search.md) and
[the Agent](cloudflare-agent.md).

During ingestion a model can propose source-anchored narrative relationships.
Pandect stores the endpoints, qualification, exact passage and originating result
in PostgreSQL. Reviewing a lead records an attributable decision. Evidence chat can
follow an unreviewed lead, and reopens its source before citing it.

`core.analysis.published` owns shared queries for saved analysis and its
extracted passages. `core.evidence.source_clocks` owns how original timestamps
are classified for chronology, search, and chat.

The core parser runner uses isolated Python subprocesses, resource limits,
bounded input/output, and a fixed dispatch allowlist. Domain parsers are Django-free
and never load settings/models in a child process. Type-specific processing stays
in its domain, including text methods reused for document or conversation text.
`core.parsers.read_source` verifies the case storage key, byte count, and
checksum for bounded previews and parser-backed analysis. Audio playback verifies
the original in chunks and passes the seekable file to the isolated parser for
format and duration inspection. `core.csv_import`
shares bounded CSV reading and local timestamp resolution. Import format rules
and error messages live with the phone, vehicle and
[travel manifest](evidence.md#travel-manifest-csv) importers. The document
app reads at most 32 KiB and 25 traveler rows synchronously. It verifies the
file outside the case lock, then checks the active source, current role and
reviewed choices again during atomic publication. The case stores one
versioned review per original, with separate, row-specific person links.
Audio decoding uses pinned PyAV with bundled FFmpeg libraries inside this same
boundary; no FFmpeg executable or separate service is required. See the
[recording profiles and bounds](original-previews.md#recordings).

Domain `analysis/` packages separate `deterministic`, `metadata`, `ai`, and
`external` processing. The bounded parser prepares metadata-free images or
rendered PDF pages for OCR through the configured Cloudflare vision route.
Geographic services keep their independently configured destinations. Domain
`workflows.py` modules combine categories without changing investigator choices
or parameters. Core dispatches reports; phone owns call calculations and geo
owns vehicle-location calculations.

## Interface delivery and live updates

The case shell follows [DESIGN.md](../DESIGN.md) and uses the
[shared icons](../ui/static/ui/icons/README.md). Django owns the canonical
page, permissions, forms and fragments. Locally served
[htmx](../ui/static/ui/vendor/htmx/README.md) enhances same-case navigation
and paging. Private HTML is fetched again on history navigation.
The workspace script cancels pending visits on every history traversal, even
when Forward returns to the page already on screen. While Back loads a page,
scroll and focus events from the old view cannot rewrite the destination.
Private HTML refreshes use `PandectPrivateSession.fetchHTML` to check the
response and session before parsing. Each reader owns its own cancellation,
stale-response checks and replacement target. The analysis source picker and
writing message count remove their handlers when the investigator leaves the page.
Case switches, entry to Processing, and transitions across map tile security
policies use document navigation. Ordinary links and form submissions work
without JavaScript.

PostgreSQL maintains case activity revisions inside domain write transactions,
including bulk writes. Each new evidence or processing model registers the
collections it affects in a migration. A transactional notification wakes a
shared PostgreSQL listener in each ASGI web worker. The same-origin
`/events/cases/<uuid>/` endpoint sends an invalidation signal to visible,
authorized case tabs. The browser checks current counts, revisions and case
access when a tab becomes visible. If an earlier check is still running, the
tab requests a fresh snapshot after it finishes. It also reconciles on stream
connection and after changes. Existing authorized HTML fragments use
`X-Pandect-Live: 1` for progress and `X-Pandect-Live: collection` for
collection results. Processing status updates automatically. Populated and
filtered lists offer an explicit in-place update, while untouched empty People
and Vehicles lists can show the first record automatically. Polling covers a
stream outage, with a manual retry when automatic updates pause. Returning to
a paused tab checks the session and case role using the activity endpoint
without resuming progress requests. The ordinary status link remains available
without JavaScript.

The [investigation graph](analysis.md#investigation-graph) uses the same
stream and polling fallback. A request with `X-Pandect-Live: graph` renders
the current graph and reader together. The server rechecks the role and
activity revisions after rendering. A concurrent write returns 409 for a
fresh read. The optional `X-Pandect-Graph-Record` UUID locates a focused row
only within the authorized group and day. The live revisions include the
existing search counter, which advances with person point-of-interest
writes. Permanent deletion inventory checks keep their own revision set.

[Case access notifications](../cases/migrations/0023_case_access_events.py)
wake the same listener on removal or a change of membership, a change of
owner, suspension or deletion. The notification carries only the affected
case UUID. Each connection checks its own current access before receiving an
event. These triggers add no counters and perform no backfill.

## Session and access checks

Private tabs outside the case workspace check a session marker on return through a dedicated
account, product or admin endpoint. These requests omit the page URL and
referrer so a visibility change cannot repeat a search or invitation action.
Product checks require a verified account. Admin checks also bind the marker
to staff privileges, permissions and case memberships.
When the browser restores one of these pages from its back-forward cache,
keep the document hidden until a session check succeeds. A failed check clears
the page. A successful check permits a fresh read with current access checks.

Product entry points require an active account with a verified allauth email.
Case authorization is separate from Django staff/model permissions. Current roles
and parent-case ownership are checked on every relevant request and again inside
case-locked mutations. Invitation acceptance is bound to the invited verified
email and never silently changes an existing membership or transfers ownership.

Shared routes use `core:evidence:*` and `core:analysis:*`. Specialized routes
live in `geo`, `phone`, `socialmedia`, and `vehicle`. Case, person and evidence
edits detect stale revisions and preserve drafts for review.

Account, case, and invitation responses disable caching and cross-origin
referrers while preserving same-origin CSRF validation. Access logs redact query
strings and invitation, email-confirmation, and password-reset keys; proxies need
matching treatment. See [operations](operations.md).
