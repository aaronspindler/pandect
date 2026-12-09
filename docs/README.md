# Pandect documentation

Start with [AGENTS.md](../AGENTS.md) for contributor rules,
[PRINCIPLES.md](../PRINCIPLES.md) for project principles, and
[DESIGN.md](../DESIGN.md) for shared interface standards. Use the owning guides
below for current behavior and procedures. The [archive](archive/README.md)
contains dated reports.

## Setup and operation

- [Development, configuration, and uv](development.md)
- [Architecture, runtime versions, app ownership, and migration baseline](architecture.md)
- [Background workers, diagnostics, and recovery](background-tasks.md)
- [Operations, storage, backup, and recovery](operations.md)
- [Dokploy deployment](operations.md#first-dokploy-deployment)
- [Request audit storage and superuser history](request-activity.md)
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
