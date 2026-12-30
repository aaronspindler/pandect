# Pandect documentation

New to Pandect? Start with the [project overview](../README.md) or
[run it locally](development.md#first-run). To work in an existing installation,
start with [investigation workflows](#investigation-workflows).

## Setup and operation

- [Install and configure Pandect](development.md),
  [run Python on the host](development.md#run-python-on-the-host)
  or [deploy with Dokploy](operations.md#first-dokploy-deployment).
- [Operate the services](operations.md),
  [upgrade an existing installation](operations.md#upgrades-and-hosted-deployment)
  or [diagnose and recover background work](background-tasks.md).
- [Back up and restore the installation](operations.md#database-backup-and-restoration),
  [configure private R2 storage](operations.md#private-cloudflare-r2-media-storage)
  or [manage transfer limits](operations.md#case-transfer).
- [Configure request auditing and inspect superuser history](request-activity.md).

### Local processing and external services

- Check the [case setting](cases.md#external-ai-and-hosted-search), the
  [installation air-gap setting](operations.md#air-gap-mode) and
  [what runs on the Pandect host](local-analysis.md).
- Configure [model routes](analysis.md#external-ai-configuration),
  [private case search](cloudflare-search.md) and the
  [Cloudflare Agent for Evidence chat](cloudflare-agent.md).
- Configure [map tiles](maps.md#operator-configuration),
  [geocoding and address estimates](analysis-locations.md#geocoding-configuration-and-estimate-selection)
  and [geographic reference data](analysis-geographic-context.md#operator-configuration).

## Investigation workflows

### Set up a case

- [Create a case and manage access](cases.md), [invite collaborators](cases.md#invitations)
  or [change account and timezone settings](cases.md#account-settings).
- [Record people and social accounts](people.md), [vehicles](vehicles.md)
  or [points of interest](maps.md#person-points-of-interest).
- Check [case administration permissions](cases.md#django-admin) or
  [individual evidence deletion rules](evidence.md#permanent-deletion).

### Add and inspect evidence

- [Upload files or add a record](evidence.md#investigator-workflow),
  [review duplicates](evidence.md#duplicate-checks),
  [inspect a captured web response](original-previews.md#inspect-a-warc-response) or
  [inspect originals and recordings](original-previews.md).
- Import messages from [CSV](analysis-communications.md#message-csv-imports),
  [HTML](analysis-communications.md#message-html-imports),
  [Instagram](analysis-communications.md#instagram-message-imports)
  or [screenshots](analysis-communications.md#message-screenshot-imports).
- [Review a supplied public Telegram channel](telegram.md) and compare posts.
- [Import call history](evidence.md#call-history-csv-import),
  [attach call material](evidence.md#retained-call-material)
  or [read and compare conversations](evidence.md#reading-conversations).
- [Review a travel manifest](evidence.md#travel-manifest-csv) and check a
  traveler against an exact CSV row.
- [Import vehicle locations](vehicle-location-imports.md),
  [follow trips on the map](maps.md) or [browse the chronology](chronology.md).

### Review findings and share work

- [Catch up on recorded case changes with a weekly digest](cases.md#weekly-case-digests).
- [Follow automatic checks](analysis.md#retained-processing),
  [review findings](analysis.md#findings-and-related-records) and
  [mark important items and add dated notes](cases.md#important-items).
- Choose a method for [documents and media](analysis-extraction.md),
  [messages and writing](analysis-communications.md),
  [locations and plans](analysis-locations.md) or
  [geographic context](analysis-geographic-context.md).
- [Search and read reports](analysis.md#reports-and-search),
  [ask a question in Evidence chat](analysis.md#evidence-chat)
  or [read retained synthesis results](synthesis.md).
- [Assign a follow-up](cases.md#follow-ups) and review the evidence for its resolution.
- [Review, compare and download graph selections](analysis.md#graph-handoffs).
- [Prepare an evidence packet](evidence.md#evidence-packets) for selected excerpts.
  To move an investigation between installations, [transfer the case](cases.md#transfer-a-case).

## Writing analysis and benchmarks

Use [Compare two writing samples](pair-authorship.md) for a pair or
[Find similar writers](analysis-communications.md#find-similar-writers) for a
case-wide search. The studies below describe specific datasets and methods.
A lead neither identifies a writer nor establishes a probability of authorship.

- Pair comparisons cover [short messages](pair-authorship-benchmark.md)
  and [single-topic study chats](pair-authorship-study.md).
- Ranking studies cover [conversation searches](conversation-writer-ranking-benchmark.md),
  [PhotoBook chats](photobook-writer-search.md),
  [a frozen model tested on other datasets](frozen-writer-transfer.md) and
  [leave-one-dataset-out searches](multicorpus-writer-search.md).

## Design and planning

- Follow the [contributor guide](../AGENTS.md), [project principles](../PRINCIPLES.md)
  and [security reporting policy](../SECURITY.md).
- Check [architecture and app ownership](architecture.md) and
  [validation, browser tests and CI](validation.md).
- Apply the [design standard](../DESIGN.md) and [screen specifications](interface-design.md).
  See [review coverage](interface-review.md) and [design assets](design/README.md).
- Maintain the [public pages](marketing.md) and [reusable copy](marketing-copy.md).
- The [analysis roadmap](evidence-analysis-roadmap.md) covers future work.
  The [archive](archive/README.md) preserves dated reviews and experiments.

## Codex project configuration

In a trusted session, select GPT-6 Astra for planning and the
[configured implementation model](../.codex/config.toml) for coding. Choose
Fast when available. The project config sets planning effort. Select the
planning model and service tier in the session.

### Simplicity review

1. After validation, give the [Agentics](https://github.com/aaronspindler/agentics)
   `simplicity_reviewer` the task requirements and final scoped diff. Include
   new files and exclude unrelated edits, including edits in the same file.
   The reviewer must work read-only and must not delegate.
2. If the role is unavailable, use another reviewer with the same limits. Ask
   them to flag unnecessary complexity or duplication while preserving the
   safeguards in [PRINCIPLES.md](../PRINCIPLES.md). If you have the Agentics CLI,
   install the shared role with `agentics install --agent simplicity_reviewer`
   and start a new session.
3. Wait for findings and resolve material issues. After substantive fixes,
   rerun affected checks and repeat the review. Report remaining findings,
   a fallback reviewer, or why review could not run.
