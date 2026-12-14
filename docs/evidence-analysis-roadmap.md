# Evidence analysis implementation roadmap

Future priorities. See [case analysis](analysis.md) and the
[workflow index](README.md#investigation-workflows) for current capabilities.

## Qualify interpretation and related-passage retrieval

Extend the [fictional qualification](retrieval-qualification.md#results-from-13-december-2026)
to representative sanitized selections with supporting and contrary passages,
negation, cancellation, hearsay, ambiguous references, unknowns and abstention.
Retain model and runtime identities. Measure interpretation separately from
quotation agreement. Mocked tests alone cannot establish quality.

Evaluate paraphrases, negation, ambiguous references and irrelevant hits on
representative sanitized cases. Current [search](cloudflare-search.md) retrieves
source-linked passages per case, including on the All cases page. Future work
includes broader event-date inference, entity resolution and extending the
[Investigation graph](analysis.md#investigation-graph) beyond saved citations.

**Complete when:** investigators can inspect sources for every candidate link or
summary claim and reject suggestions without changing originals. Unavailable
evidence cannot leak through retrieval or generated answers.

## Then: targeted specialist tools

Visual or entity-linking additions to [sighting groups](analysis.md#sighting-groups)
need exact source anchors and reviewable comparisons.

- **Images and plates:** improve supported plate conditions and qualify
  [pair comparison](analysis-extraction.md#comparing-two-images) on representative
  photographs, shared templates and small crops. Retain ambiguous readings,
  source regions and alternatives. Similarity establishes neither the same
  capture nor owner/driver.
- **Structured documents:** define formats before adding tables, forms and
  transactions. Preserve units, headers, row/column meaning, subtotals and document
  type before aggregation.
- **Face grouping/reference comparison:** require quality screening, attributed
  references, false-match evaluation, no-match outcomes, review and a compatible
  configured inference route.
- **Demand-led additions:** translation, speaker separation, barcode formats
  beyond [QR exhibit labels](analysis-extraction.md#qr-exhibit-labels), document
  classification and object/scene labels. Prioritize these only for a concrete
  supported workflow.

**Complete when:** representative material needs less review work while exposing
errors, alternatives and source anchors. Evaluate negatives and resource limits
before making quality claims.

## Conditional research backlog

Population-specific calibration of [pairwise authorship comparisons](pair-authorship.md),
reference-voice and handwriting/signature comparison, visual landmark
inference, manipulation triage and video need a concrete use, suitable evaluation
material, compatible processing and useful abstention. They should not delay
source linking.

Evaluate the [two-writer sequence comparison](analysis-communications.md#compare-two-writers)
on representative confirmed writing, including changes in topic, channel and
audience, before claiming field accuracy. For the [case-wide writing search](analysis-communications.md#find-similar-writers),
the [SMS and controlled-chat benchmark](conversation-writer-ranking-benchmark.md)
measures how often the search names someone when the sending account is absent
and how many correct leads survive the stricter rule. Repeat on independently
confirmed human writers and additional genres before
estimating identification probabilities. Evaluate biometric false matches separately.
Video also needs retention, decoding, frame/time provenance and operational
bounds. Cross-case entity or biometric matching is out of scope.
Advanced road-route inference and broad semantic linking need evaluation beyond
observation grouping.

## Delivery requirements

Follow [AGENTS.md](../AGENTS.md) for integrity, access, provenance, inference and
handoff, and [validation](validation.md) for checks. Acceptance must establish
source access, understandable coverage/uncertainty, rejection without changing
originals, and failure recovery.
