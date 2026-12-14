# Validation and automation

## Choosing checks

- For documentation alone, verify accuracy against the owning source and check
  links and headings, including incoming links. Check whitespace with
  `git diff --check HEAD -- <tracked paths>` and inspect new files too.
- For application changes, run `make check`. Validate schema changes against
  PostgreSQL. Cover affected case roles, unrelated and revoked users, cross-case
  references, and private file access where relevant. For processing changes,
  cover retries and partial failures with mocked inference.
- For visible interface changes, run the affected browser journeys and complete
  the [design review](../DESIGN.md#completion-and-design-review).
- For container, startup, or asset packaging changes, also run `make compose-smoke`.
- For dependency changes, also run `make security-check`.

## Local checks

Use a disposable PostgreSQL instance and a validation-only
[local configuration](development.md#configuration). The example uses a
separate Compose project and an unused loopback port set in `.env`. Set
`POSTGRES_HOST=127.0.0.1` for the host commands and clear conflicting shell
overrides. Confirm the target before running `migrate`: it writes to
`POSTGRES_DB`. Django tests create and remove `test_<POSTGRES_DB>`, so the
role needs permission to create databases.

```sh
uv sync --locked
docker compose -p pandect-validation up -d --wait db
uv run --locked --env-file .env python manage.py migrate
uv run --locked --env-file .env make check
```

`make check` combines:

- `make static-check` runs repository hygiene, Ruff lint and format checks,
  `uv lock --check`, and Compose configuration validation.
- `make test` runs the PostgreSQL tests with `config.tests.settings`.
- `make database-check` runs Django's database/system checks and checks for
  missing migrations.

`make validate` runs configuration and database checks. `make format` rewrites
files. Direct test commands need `--settings=config.tests.settings`. Override
Make's module with `TEST_SETTINGS=<module>` for another test configuration.
Use `TEST_ARGS` to pass additional Django test options, such as
`make test TEST_ARGS='--noinput --parallel 2 --timing'`.
Routine tests use synthetic fixtures and storage, source assets, and mocked
provider transport. Test settings clear live provider destinations and credentials.
Install `age` and `age-keygen` on the test host to exercise encrypted case
transfer. Tests that require these tools skip when either one is unavailable.

Keep tests, browser journeys, fixtures, and test helpers in the owning app's
`tests/` package. Run browser journeys explicitly through `make browser-check`
or by their module labels.

`make compose-smoke` needs Docker with Compose v2, Buildx, and host `python3`.
It uses a temporary project, fresh volumes, random loopback ports, and synthetic
configuration. It clears inherited `COMPOSE_*` overrides before invoking Compose.
It exercises the non-debug static manifest, shared web/worker
image, both Redis queues through one local worker, private storage and processing.
The AAC recording probe uses the isolated transcription parser and WAV encoder.
The request audit probe sends a signed-in POST and a case event stream through
Gunicorn, replaces the web container, then verifies PostgreSQL history and
the superuser body download through the replacement.
The native test jobs also create a separate `test_request_activity` database.
For equivalent local coverage, point `PANDECT_REQUEST_ACTIVITY_TEST_DSN` at a
disposable PostgreSQL database with that name and a role allowed to create test
roles. The tests recreate its audit schema and exercise more than a million rows.
The smoke test checks that Flower shows distinct task types without exposing
domain arguments. It also verifies explicit dispatch recovery after a broker
outage, retained messages after a Redis restart, and queue execution through
the hosted worker entrypoint after it migrates an empty database.
On exit, the [smoke script](../scripts/compose-smoke.sh) removes its temporary
stack and volumes. When it builds the application image, it also removes that
image, its dedicated builder, and its build cache.
Use `sh scripts/compose-smoke.sh <local-image>` to test a prebuilt application
image by ID and keep it for reuse. Docker can reuse cached service images and
pull any missing ones.

With the development Chromium installed,
`PANDECT_SMOKE_WORKSPACE_BROWSER=1 make compose-smoke` exercises job updates
through a temporary nginx proxy under concurrent uploads, downloads and streams.
It checks a two-second local p95 target across 30 browser tabs in two synthetic
cases, with separate investigators to stay within the case and account stream
limits. Use the
[hosted rollout checks](operations.md#first-dokploy-deployment) for the actual
ingress and deployment.

`make security-check` needs advisory-service internet access. It uses pip-audit
on the hash-locked Python graph, including developer dependencies.
For the Cloudflare Worker, follow the [local checks](cloudflare-agent.md#configure-the-private-route).

## Repository hygiene

Pandect's repository is public. Never commit/push local test evidence, including
synthetic imports, exports, and browser artifacts. Keep it under ignored `data/`
or outside the checkout; generate fixtures in code. Static UI assets and reviewed
design illustrations are source assets, never evidence storage.

Install the versioned Git hooks in every clone before creating commits or pushing:

```sh
make install-hooks
make repository-check
```

The installer sets `core.hooksPath` to `.githooks`; reconcile existing custom hooks
first. Pre-commit checks the whole staged tree, including force-added ignored
paths. Pre-push checks every outgoing branch/tag's history: later deletion of
evidence does not unblock a push. Branch/tag deletions are allowed. Both hooks
use `python3`, without Django settings or a database.

The checker rejects runtime/evidence directories, environment files except the
two root examples, dumps, document/message/location exports, archives, recordings,
and images outside static/design directories. It reports categories/counts without
reading or printing evidence contents or filenames. `make repository-check`
checks the index and locally reachable history. CI fetches full history and runs
it through `make static-check`. Shallow clones require `git fetch --unshallow` first.

Run the Git integration regression tests without a database:

```sh
uv run --locked python -m unittest config.tests.test_repository_hygiene
```

Checks recognize paths/formats, not private content in source text or allowed
assets. Review the exact staged diff and outgoing commits. Hooks can be bypassed;
CI runs after upload. On failure, keep material local and remove it from every
outgoing commit before pushing; later deletion is insufficient. Do not force-push
or rewrite shared history as routine validation.

## Evidence chat qualification

Use the [fictional retrieval and interpretation exercise](retrieval-qualification.md)
to score private Case Search, Evidence chat and Compare a claim separately.
The offline scorer accepts coded observations from a reviewed run.

Use synthetic evidence, a disposable PostgreSQL database and an isolated search
namespace. Exercise two cases, revoked access, duplicate remote acknowledgements,
conflicting statements, an unsupported conclusion and an exact passage in a long
transcript. Compare a fresh installation and an upgrade with saved citations.
See [the Agent integration](cloudflare-agent.md) and [search lifecycle](cloudflare-search.md).

## Browser checks

Run the live-server suites with the same isolated PostgreSQL setup:

```sh
uv sync --locked
uv run --locked playwright install chromium webkit
uv run --locked --env-file .env make browser-check
```

On Linux, also install browser OS dependencies with
`uv run --locked playwright install --with-deps chromium webkit`. The
[Makefile](../Makefile) owns the suite list. `PANDECT_BROWSER_ENGINES` accepts
`chromium`, `webkit`, or `chromium,webkit` (the default).

Set `PANDECT_BROWSER_CAPTURE=1` to write passing screenshots for visual review.
Browser checks retain their layout assertions and attempt a capture on failure.
`PANDECT_BROWSER_ARTIFACTS`
overrides paths for the shared harness and marketing within
`data/validation/`. Paths and symlinks escaping that directory are rejected.
Map captures use `data/validation/maps`. Keep artifacts local and synthetic.

Use accessible roles and named regions. Synchronize each action with a state
that distinguishes its result from the previous page.

- Wait for the destination URL or new content before reading `page.url`,
  querying a submitted record or opening a panel. When two actions redirect
  to the same URL, wait for the specific success message.
- For keyboard navigation to a fragment, let the destination load and place
  focus before sending the next key. A visible heading can appear earlier.
- Before `set_input_files()` on a picker revealed by JavaScript, assert that
  it is visible. Playwright can populate a hidden input before the page
  installs its change handler.

Reproduce suspected timing failures with a delayed script or response in a
local fixture. Keep fixed sleeps and blanket retries out of the journeys.

Use `BrowserTestCase` for investigator journeys or `BrowserLiveServerTestCase`
for suites that manage their own Playwright sessions. Both wait for active
requests to finish before Django flushes PostgreSQL. Closing the browser
can leave a request holding database locks.

For journeys that begin after sign-in, the shared `authenticate` helper sets
the session and device timezone cookies before opening the first page. Use
the sign-in UI to test login or automatic timezone detection itself.

## Focused checks

Pass an owning app's module, class, or method for focused checks. Browser modules
use the same command and isolated database setup:

```sh
uv run --locked --env-file .env python manage.py test --settings=config.tests.settings image.tests.test_previews --noinput
uv run --locked --env-file .env python manage.py test --settings=config.tests.settings image.tests.browser.ImagePreviewBrowserTests.test_image_evidence_preview_and_download --noinput
```

When changing isolation boundaries, verify with synthetic records in separate
cases, including two cases the same investigator can access. Cover account-only
settings, case roles and revocation, normal and enhanced page loads, search and
live activity, private file reads and exports, and worker retries or publication.
Check both allowed results and rejected foreign references. Browser checks
should exercise account changes and navigational history in one browser context.

Shared execution and publication tests live in `core.analysis.tests`; concrete
processing tests live in their domain apps. For a focused parser check:

```sh
uv run --locked --env-file .env python manage.py test --settings=config.tests.settings core.analysis.tests.test_parser_dispatch document.tests.test_analysis image.tests.test_analysis image.tests.test_ocr image.tests.test_plates core.analysis.tests.test_plates audio.tests.test_analysis geo.tests.test_geographic_context --noinput
```

To reproduce the findings resource benchmark and populated-database backfill check:

```sh
uv run --locked --env-file .env python manage.py test core.analysis.tests.test_catalogue_bounds core.analysis.tests.test_catalogue_migrations --settings=config.tests.settings --noinput
```

### Hosted search and inference

Routine tests mock Cloudflare and use PostgreSQL. A provider qualification must
use disposable case instances and generated evidence. Verify OCR page and region
anchors and recording timestamps against the fixture originals. Exercise an
approved external model and Workers AI separately and record their actual
routing, usage and citation outcomes.

To qualify [message leads](analysis-communications.md#automatic-message-leads),
label held-out synthetic conversations before scanning them. Include conflicting
direct accounts sent days apart about the same event, a resolved correction,
a group secrecy request, a standalone channel hint, a denial and an ordinary
conversation. Compare the saved input IDs with the expected pairs first. Then
check category, speaker and exact quotations. Count missed pairs separately
from missed or unsupported interpretations for each category. Record the model
route and comparison limits with the results.

## GitHub Actions

The [CI workflow](../.github/workflows/ci.yml) always classifies changes, checks
whitespace when it has a comparison range, uses full Git history for repository
hygiene, and runs static and automation contract checks. Full runs also exercise:

- Fresh PostgreSQL migrations, application tests with two Django test processes,
  and database validation on native Linux AMD64 and ARM64 runners. Django makes
  a separate test database for each process and uses the development dependency
  `tblib` to report failures with their tracebacks. The job logs include fixture
  timing and the 20 slowest tests per architecture.
- Compose image build and smoke on both architectures in jobs that run alongside
  the PostgreSQL tests. Smoke uses its own disposable Compose stack.
- Chromium and WebKit journeys in separate Linux jobs. Each runs two Makefile
  test groups in parallel with distinct PostgreSQL test databases and capture
  directories. Both groups must pass. `make browser-check` runs the same suites
  together locally. The hosted browser jobs install Ubuntu dependencies separately
  from the Playwright browser binaries and direct the affected EC2 mirror to the
  primary Ubuntu archive. The Chromium job installs only the headless shell.
  Django's live-server tests use polling by default because that fixture runs on
  WSGI. Stream-specific tests opt in, and the Compose browser probe exercises
  the real ASGI stream.
- Encrypted case transfer in the PostgreSQL and browser jobs, using `age`
  installed on test runners using the same checksum-verified artifacts as the
  production image.
- Local installation, tests and bundling of the Cloudflare investigation Worker.
- The locked Python dependency audit. The Worker also fails on high or critical
  npm findings when its manifest or lockfile changes, or when classification is
  unavailable. A [separate workflow](../.github/workflows/security.yml) runs both
  audits weekly and on demand.

The [shared uv action](../.github/actions/setup-uv/action.yml) pins uv, requires
checksums and restores the dependency cache. The workflows choose which jobs
can save it and own the native BuildKit cache scopes. CI removes its locally
built smoke image after the test and tears down its Buildx builder
at job exit. [CD](operations.md#continuous-deployment)
builds again from the tested source and uses the matching architecture's cache.
Full CI jobs restore caches and the designated `main` push jobs save them.
The release checks below cover public image scans. Set up GitHub-managed CodeQL
for repositories that use it and verify it in security settings. GitHub
[rejects advanced workflow uploads while default setup is enabled](https://docs.github.com/en/code-security/reference/code-scanning/troubleshoot-analysis-errors/two-codeql-workflows).

To reproduce the offline automation checks in the static CI job, run the
following from the checkout. They cover change classification, deployment
and release helpers, smoke-test setup, browser inventory and captured artifacts.

```sh
uv run --locked python -m unittest \
  config.tests.test_ci_changes config.tests.test_dokploy_deploy \
  config.tests.test_github_release config.tests.test_compose_smoke \
  config.tests.test_browser_inventory config.tests.test_browser_artifacts
```

Treat local checks, hosted CI and live deployment verification as separate evidence.

### CI classification and the merge gate

CI always reports **CI status**. Static checks and automation contract tests
still run for documentation-only changes. The eligible paths are Markdown under
`docs/` and the root `README.md`, `AGENTS.md`, `DESIGN.md`, `PRINCIPLES.md`,
and `SECURITY.md`. The final check accepts skipped application jobs only after
successful explicit classification.

For pull requests, CI checks changes from the merge base to the PR head including
both sides of a rename. For upstream `main`, it starts at the tested commit in
the newest explicit successful `pandect-rollout` deployment record for
`production`. That must be the latest rollout and on current first-parent
history. CI checks intermediate changes even if later reverted. Missing records,
uncertain rollouts, forced updates, unavailable history and Git/API errors
require full coverage. Manual runs always select full coverage.
Classification, deployment and release creation share the
[workflow input checks](../scripts/workflow_inputs.py). The recorded CI run ID
must be a positive decimal string of at most 20 digits with no leading zero.
If that check fails, CI uses full coverage.
PR, manual and push runs use separate cancellation groups. A manual run on
`main` leaves the deployable push run active.

[CD preflight](operations.md#continuous-deployment) requires the explicit
validation decision and checks the triggering attempt before production
credentials are available. Full runs require both native test and smoke results.
Earlier CI runs carried smoke results in their native test jobs. Confirmed
documentation-only changes skip image publication, rollout, and release. The
same applies after full CI when a trusted push changes only a combination of
recognized documentation, paths in `tests/` directories, and
`cloudflare/investigator/`. Runtime inputs and deployment helpers remain
release-eligible. The Worker has its own operator-owned route and
[validation steps](cloudflare-agent.md#configure-the-private-route).

For a new GitHub branch protection setup, require **CI status** from GitHub
Actions on `main` after GitHub has registered a successful result for it.
Verify the merge box blocks a
failed PR and accepts both a green full run and a docs-only run with the expected
skips. Choose the direct-push and administrator policy with the repository
owner. CD separately verifies the required results of the exact main push.

## Public release checks

For every contribution or release, review and scan the exact source, Git refs,
and materials being published for credentials, private infrastructure details,
and investigation material. Before making a repository public, also review
retained issues, pull requests, attachments, Actions logs, and artifacts.
Confirm that the source license, third-party notices, and private reporting
instructions cover the release.
Verify CodeQL and the repository's secret scanning and push protection settings
for the public repository.

For public image distribution, record each platform image digest and its source
revision. Inspect the image's package inventory and provenance, review applicable
redistribution terms for the base image and bundled libraries, and retain
required notices and corresponding source where applicable. Run a container
vulnerability scan on each exact digest and review the results before publication.
Repeat these checks for separately distributed inference images and model artifacts.

References: [GitHub visibility consequences](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/managing-repository-settings/setting-repository-visibility)
and [GitHub secret scanning](https://docs.github.com/en/code-security/concepts/secret-security/secret-scanning).

## Dependabot

The [Dependabot configuration](../.github/dependabot.yml) checks uv, Docker,
npm, and GitHub Actions daily. uv, Docker and Actions group version updates,
with up to five open PRs per ecosystem. npm checks the Cloudflare Worker
separately. Review security-update settings in GitHub.

uv updates both `pyproject.toml` and `uv.lock`, including developer dependencies.
The Docker group excludes Python image updates and PostgreSQL major upgrades.
The production Dockerfile uses the upstream multi-platform manifest digests for
uv and Python. When changing the exact Python runtime pin, verify the digest
for the tagged base and confirm that it includes Linux AMD64 and ARM64.
Follow the [coordinated runtime pins](architecture.md#runtime-decisions) for
Python changes and plan a data migration for PostgreSQL major upgrades.
