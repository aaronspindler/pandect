# Pandect documentation

Start with the [contributor guide](../AGENTS.md). Apply the
[project principles](../PRINCIPLES.md) to every change and the
[design standard](../DESIGN.md) to interface changes. Use the guides below for
current behavior and the [archive](archive/README.md) for dated reports.

## Setup and operation

- [Development, configuration, and uv](development.md)
- [Architecture, runtime versions, app ownership, and migration baseline](architecture.md)
- [Background workers, diagnostics, and recovery](background-tasks.md)
- [Operations, storage, backup, and recovery](operations.md)
- [Dokploy deployment](operations.md#first-dokploy-deployment)
- [Hosted request activity and operator searches](request-activity.md)
- [Validation, browser checks, CI, and Dependabot](validation.md)

## Investigation workflows

- [Cases, invitations, permissions, and scoped administration](cases.md)
- [People](people.md) and [vehicles](vehicles.md)
- [Evidence, communications, retention, and private downloads](evidence.md)
- [Vehicle locations and Asset Location CSV imports](vehicle-location-imports.md)
- [Analysis, reports, and external AI configuration](analysis.md), with focused
  guides for [extraction](analysis-extraction.md),
  [communications](analysis-communications.md), and [locations](analysis-locations.md)
- [Original image, document, and recording previews](original-previews.md)
- [Chronology](chronology.md)
- [Evidence chat and cited answers](analysis.md#evidence-chat)
- [Retained question-driven synthesis results](synthesis.md)
- [Cloudflare AI Search](cloudflare-search.md) · [Cloudflare investigation Agent](cloudflare-agent.md) · [Model routes](local-analysis.md)
- [Geographic context and retained map references](analysis-geographic-context.md)
- [Investigation maps and location coverage](maps.md)

## Design and planning

- [Investigator screens and workflows](interface-design.md)
- [Interface review coverage and archived results](interface-review.md)
- [Design references and assets](design/README.md)
- [Public marketing pages](marketing.md)
- [Project descriptions and reusable marketing copy](marketing-copy.md)
- [Analysis roadmap](evidence-analysis-roadmap.md)

## Codex project configuration

When switching modes in a trusted session, select GPT-6 Astra for planning or
the [configured implementation model](../.codex/config.toml) for coding. Use
Fast for both. The project setting `plan_mode_reasoning_effort` sets effort
only.

### Simplicity review

If the [Agentics](https://github.com/aaronspindler/agentics) reviewer is missing,
run `agentics install --agent simplicity_reviewer` and start a new session.

1. After validation, give `simplicity_reviewer` the task requirements and the
   final diff. Include new files and exclude unrelated edits, even within a
   changed file. The reviewer works read-only and must not invoke another reviewer.
2. Wait for findings and resolve material issues. After substantive fixes, rerun
   the affected checks and repeat the review.
3. Report remaining findings. If the custom role cannot load, delegate its
   shared instructions to a read-only reviewer and disclose the fallback. If
   review could not run, say why.
