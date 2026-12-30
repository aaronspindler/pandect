UV ?= uv
RUN = $(UV) run --locked
TEST_SETTINGS ?= config.tests.settings
TEST_ARGS ?=

BROWSER_TEST = $(RUN) python manage.py test --noinput --durations=10 --settings=$(TEST_SETTINGS)
BROWSER_GROUP_1 = \
	config.tests.browser \
	request_activity.tests.browser \
	accounts.tests.preferences_browser \
	cases.tests.collaboration_browser \
	cases.tests.brief_history_browser \
	geo.tests.vehicle_import_browser \
	geo.tests.records_browser \
	people.tests.social_accounts_browser \
	core.evidence.tests.date_review_browser \
	core.evidence.tests.time_comparison_browser \
	core.evidence.tests.reader_browser \
	core.evidence.tests.intake_browser \
	core.evidence.tests.deletion_browser \
	cases.tests.transfer_browser \
	cases.tests.follow_up_browser \
	marketing.tests.browser \
	core.case_search.tests.browser \
	core.evidence.tests.bulk_admin_browser \
	core.evidence.tests.packet_browser \
	core.tests.important_browser \
	geo.tests.map_browser \
	geo.tests.journey_claim_browser \
	ui.tests.live_browser \
	ui.tests.workspace_browser \
	ui.tests.dialog_browser
BROWSER_GROUP_2 = \
	core.analysis.tests.browser \
	core.analysis.tests.context_browser \
	core.analysis.tests.workflow_browser \
	core.analysis.tests.sighting_browser \
	core.analysis.tests.reprocessing_browser \
	core.evidence_chat.tests.browser \
	image.tests.browser \
	image.tests.assignment_browser \
	document.tests.browser \
	document.tests.manifest_browser \
	audio.tests.browser \
	audio.tests.review_browser \
	phone.tests.imessage_browser \
	phone.tests.instagram_browser \
	phone.tests.screenshot_browser \
	phone.tests.screenshot_transcript_browser \
	phone.tests.call_history_browser \
	phone.tests.conversation_browser \
	phone.tests.sms_browser \
	socialmedia.tests.event_browser \
	socialmedia.tests.sherlock_browser \
	socialmedia.tests.telegram_browser \
	text.tests.claim_comparison_browser \
	text.tests.writing_browser

.PHONY: sync run lint format test configuration-check database-check static-check validate check security-check compose-smoke browser-check browser-check-group-1 browser-check-group-2 browser-test-modules repository-check install-hooks prune

sync:
	$(UV) sync --locked

run:
	docker compose build
	docker compose stop --timeout -1 worker
	docker compose stop web
	docker compose up -d --wait db redis
	docker compose run --rm --no-deps -T web python manage.py migrate --noinput
	docker compose run --rm --no-deps -T web python manage.py queue_message_lead_scans
	docker compose up --no-build --wait

lint:
	$(RUN) ruff check .
	$(RUN) ruff format --check .

format:
	$(RUN) ruff check --fix .
	$(RUN) ruff format .

test:
	$(RUN) python manage.py test --settings=$(TEST_SETTINGS) $(TEST_ARGS)

browser-check:
	$(BROWSER_TEST) $(BROWSER_GROUP_1) $(BROWSER_GROUP_2)

browser-test-modules:
	@printf '%s\n' '$(BROWSER_GROUP_1)' '$(BROWSER_GROUP_2)'

browser-check-group-1:
	POSTGRES_DB="$${POSTGRES_DB:-pandect}_1" \
	PANDECT_BROWSER_ARTIFACTS="$${PANDECT_BROWSER_ARTIFACTS:-data/validation/browser}/group-1" \
	$(BROWSER_TEST) $(BROWSER_GROUP_1)

browser-check-group-2:
	POSTGRES_DB="$${POSTGRES_DB:-pandect}_2" \
	PANDECT_BROWSER_ARTIFACTS="$${PANDECT_BROWSER_ARTIFACTS:-data/validation/browser}/group-2" \
	$(BROWSER_TEST) $(BROWSER_GROUP_2)

configuration-check:
	$(UV) lock --check
	docker compose config --quiet

database-check:
	$(RUN) python manage.py check --database default
	$(RUN) python manage.py makemigrations --check --dry-run

static-check: repository-check lint configuration-check

validate: configuration-check database-check

repository-check:
	$(RUN) python scripts/check-repository-hygiene.py --staged
	$(RUN) python scripts/check-repository-hygiene.py --history

install-hooks:
	git config --local core.hooksPath .githooks

prune:
	sh scripts/prune-branches.sh

check: static-check test database-check

# Audit the resolved graph without pip resolving a different set of packages.
security-check:
	@set -eu; requirements=$$(mktemp); trap 'rm -f "$$requirements"' EXIT; \
	$(UV) export --locked --no-emit-project --format requirements-txt > "$$requirements"; \
	$(RUN) python scripts/audit_dependencies.py "$$requirements"

compose-smoke:
	sh scripts/compose-smoke.sh
