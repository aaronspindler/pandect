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
[Pillow’s ImageMath advisory](https://github.com/python-pillow/Pillow/security/advisories/GHSA-rr9w-vmjp-9cg9)
warns only when it is the sole finding on Pillow 13.0.0 and pip-audit lists no
fixed version. Pandect does not use ImageMath and Ruff rejects imports of
both the public and native modules. A listed fix, another finding or an
incomplete audit fails the check. Once a fixed release is available, upgrade
Pillow and remove this exception and the temporary import restrictions.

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

## Case search qualification

Use isolated PostgreSQL 18 databases. Test a fresh install and two upgrades
with synthetic records. Start one at `core.0067_hosted_search_source_availability`
and the other at `core.0069_report_suggestion_search`. Verify that
`core.0070_merge_search` joins both histories with all earlier operations
applied once. Check source availability, versions, review reasons, saved citations,
interrupted deliveries and deletion holds. Keep real credentials out of all
three runs. Exercise local search with transport and remote storage probes set to
fail on every call.

```sh
uv run --locked --env-file .env python manage.py test --settings=config.tests.settings --noinput core.case_search.tests core.evidence_chat.tests
uv run --locked --env-file .env python manage.py test --settings=config.tests.settings --noinput core.case_search.tests.qualification
```

The second command is an opt-in exercise over 1,200 generated messages. It
compares groups of 4, 8 and 16, counts files and UTF-8 bytes, checks every
message and speaker and reports how many of the 40 labelled exchanges stayed
together. This measures grouping and attribution only.

For a load trial, generate 100,000 and then one million messages. Compare
record and occurrence totals and original offsets with an independent literal
scan. Include a frequent word, a selective word, an absent term, a short name,
punctuation, overlapping starts and Unicode text. Check the query plan, peak
memory, first page time and final count time. Repeat during edits, imports
and revocation. A changed source set must invalidate suspended counts.
Compare a grouped conversation under **All records** and **Messages**.
Verify that a slow collection filter shows a notice and offers a complete
local search without presenting a partial count as final.

With separate approval for a provider trial, run the same fixed questions
from [the synthetic exercise](../core/case_search/tests/qualification.py)
in an isolated namespace. Check the first ten verified passages against the
labelled message bodies. Score a passage only when its visible or expandable
citation leads to a labelled message and quotes its body. Report preview
hits separately. Verify sender, timestamp, original, quoted range and case
for every message. When qualifying passage ranking, require the complete
labelled reply for all 40 answerable questions in the first ten passages
without adding unrelated passages to any question. Verify that the
comparison makes at most one model attempt per lookup. Keep the original
labels and grouping fixed. Compare both versions on the same completed
synthetic index. When cited context fills early slots, verify that a
literal hit survives the cutoff and other previews keep their order.
Check eligibility in both selection forms even when the list of ranked
citations stays the same size. With a full list, test adding a second
message when the last citation adds one original, several originals or
none. Include a reference to the same original from a report that the
picker excludes. Check that Chat keeps its individual citations.

Record lost hits and count passages without a labelled body in the
first ten and across the full page. Count every result on
questions about absent facts and check how many such questions receive any
results. Report ambiguous questions separately. Repeat with paraphrases
and related absent facts chosen before testing. Inspect each miss and any
increase in irrelevant results. Freeze the code before opening an independently
prepared set of new conversations and absent details. Report that result
separately, including failures. Record the model route, attempts, token usage,
latency and unavailable comparisons. Test the opt-out and invalid quotations
without sending any case material.

Score the same 40 complete replies separately among Evidence Chat’s six
related sources and the evidence picker’s 50 sources. A lead-in alone or
an expandable case result cannot satisfy either check. Count every
individual citation outside the labelled exchange as unrelated. Require
no per-question increases and no lost replies. Check both orders of
context and reply, repeated wording, a partly filled final round, and
questions about absent details. Compare identical provider responses
when isolating local ordering from variation in model output. Verify the
actual Chat turn cutoff and saved source windows separately from generated
answers. Also score the selectable checkboxes in both the packet and
analysis pickers. Verify that eligible related originals keep their search
order across types before the 25-choice limit, including when an older reply
competes with more recent originals. Confirm that a stale or ineligible hit
cannot take up a place.

Repeat paired comparisons across original text, conversations, transcripts,
extractions, file descriptions, records, findings, notes, review reasons
and AI suggestions. Rotate identical facts and distractors through several
formats. Include short phrases, multilingual questions, punctuation changes,
missing details and multi-source questions. Seal the implementation before
opening independently prepared topics. Preserve labels, complete failures,
candidate fingerprints and per-question gains and losses. Report the
proportion of unrelated first results and total unrelated results by path.
Separate any older requests requiring a different provider ranking.

Check long windows and Unicode offsets. Test that titles and other fields
cannot push the end of a short matched value out of the citation. Check
partial fields and values longer than the excerpt separately. Try to
replace a body citation with a metadata suggestion. Verify that Pandect
rejects the whole pair and still allows direct metadata matches and
chunks containing only metadata. Check that a partial match in a title
cannot hide a body citation, including when comparison is off. Showing
the body must not give the metadata match body priority at the cutoff. Only the
explicitly quoted members of a weaker passage can enter the individual
source budget.
Check that repeated excerpts cannot supply a quotation or shift its
citation. Preserve an ordinary standalone answer, the context of a brief
reply and each matching version alongside its parent. Reversing selected
passage numbers must preserve their relative vector order. Include
repeated source windows in a full six-slot Chat ranking. Test a partial
round of replies with shorter answers, a matching preview and ties across
passages, with comparison on and off. Compare both displayed citations
and saved context. Verify ties across workers when a finding cites
multiple originals.

Validate the native JSON envelope, malformed verdicts and invalid sources
in Chat. Include contradicted and unstated details, a value attributed to
the wrong property and a cited window trimmed from verification.
Try to insert an unsupported detail through a clarification or an
uncited next check alongside a valid answer. Check a supported claim,
a true but unrelated claim, conflicting accounts and a question supported
only by an unreviewed suggestion. Check that each proposed answer phrase
belongs to the draft and that its basis is present in that claim’s quotes.
Include a copied value paired with the wrong phrase in the same quote and
a supported translation. Require one relevance decision and one support
decision per claim in a single verification request. Count complete
and partial answers, correct abstentions, withheld claims, unrelated answers,
unsupported claims and failed turns separately. Record the boundary
between local orchestration and live provider calls.

Require correct citations and zero unexpected transfers or cross-case
disclosures. Simulate timeouts, duplicate deliveries, throttling, quota
exhaustion, edits, withdrawal and confirmed deletion. Then pace 1,500
synthetic uploads across multiple five-minute windows. Measure time to first
usable result and complete coverage, the 95th percentile of search latency,
usage and total cost. Agree a release budget before widening the pilot.
See [private case search](cloudflare-search.md) for capacity and rollback.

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
