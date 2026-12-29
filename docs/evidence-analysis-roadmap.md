# Evidence analysis implementation roadmap

Future priorities. See [case analysis](analysis.md) and the
[workflow index](README.md#investigation-workflows) for current capabilities.

## Qualify interpretation and related-passage retrieval

Extend the [fictional qualification](retrieval-qualification.md#results-from-13-december-2026)
to representative sanitized selections. Test [Evidence chat](analysis.md#evidence-chat)
with supporting and contrary passages, negation, cancellation, hearsay,
ambiguous references, unknowns and cases that call for abstention.
Evaluate [retained synthesis results](synthesis.md) separately. Retain model
and runtime identities. Measure interpretation separately from quotation
agreement. Mocked tests alone cannot establish quality.

Evaluate paraphrases, negation, ambiguous references and irrelevant hits on
representative sanitized cases. [Case search](cloudflare-search.md) finds
literal matches and related passages within the open case. Use the
[retrieval exercise](validation.md#case-search-qualification) to check whether
each result leads to the right source. Future work includes broader event-date
inference, entity resolution and extending the
[Investigation graph](analysis.md#investigation-graph) beyond saved citations.

**Complete when:** investigators can inspect sources for every candidate link or
summary claim and reject suggestions without changing originals. Unavailable
evidence cannot leak through retrieval or generated answers.

## Then: targeted specialist tools

Visual or entity-linking additions to [sighting groups](analysis.md#sighting-groups)
need exact source anchors and reviewable comparisons.

- **Images and plates:** extend the [18-photograph comparison](analysis-extraction.md#photograph-comparisons)
  to representative case material, especially enlarged crops and shared
  templates. Improve supported plate conditions and retain ambiguous readings,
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
and how many correct leads survive the stricter rule. The
[supervised classroom study](confirmed-writers-study.md) found false leads
even with the writer present. Field accuracy remains unknown. The
[cross-dataset experiments](multicorpus-writer-search.md) test filters
and alternative rankings. Confirm any proposed change on new populations,
including verified writers and cases with the writer absent, before adopting
it or estimating identification probabilities.

Evaluate biometric false matches separately.
Video also needs retention, decoding, frame/time provenance and operational
bounds. Cross-case entity or biometric matching is out of scope.
Advanced road-route inference and broad semantic linking need evaluation beyond
observation grouping.

## Delivery requirements

Follow [AGENTS.md](../AGENTS.md) for integrity, access, provenance, inference and
handoff, and [validation](validation.md) for checks. Acceptance must establish
source access, understandable coverage/uncertainty, rejection without changing
originals, and failure recovery.

## Issue 61 review

When this review began, 37 of the 68 original issues in
[Evidence analysis #61](https://github.com/aaronspindler/pandect/issues/61)
had already closed. This review covers the remaining 31 and three additional
priorities (#215, #204 and #223). The studies below use controlled examples.
Accuracy on case material remains unknown.

### Did the answer follow from the evidence?

For [retrieval and interpretation #215](https://github.com/aaronspindler/pandect/issues/215), the
[two-case trial #310](https://github.com/aaronspindler/pandect/pull/310)
used live services with fictional evidence. Search found all six expected
passages within the first five results per query for both sets of questions.
It also returned unrelated hits for both phrasings of the missing-record query.
Ordinary Evidence chat answered six of eight questions correctly and abstained
on both namesake questions. **Compare a claim** published one of four comparisons.
It treated a plumber’s attendance as contradicting a report that a baker
with the same name attended.

The trial used the [search receipt fix #306](https://github.com/aaronspindler/pandect/pull/306)
and [JSON reply fix #309](https://github.com/aaronspindler/pandect/pull/309).
In a [separate replay](retrieval-qualification.md#follow-up-on-13-december-2026-toronto-time),
[Compare a claim v3 #341](https://github.com/aaronspindler/pandect/pull/341)
matched all ten original labels and eight additional labels twice. The
original examples informed the changes. With the
[revised relevance instructions #340](https://github.com/aaronspindler/pandect/pull/340),
chat with selected documents found all relevant passages but still missed
both booking answers. The [later fix #342](https://github.com/aaronspindler/pandect/pull/342)
withholds uncited model leads and clarifications in selected replies. Its
effect on live answers remains unmeasured.

### Investigation tools

| Investigator question | Investigation workflow |
| --- | --- |
| [Which sources could search miss? #103](https://github.com/aaronspindler/pandect/issues/103) | [Show indexing gaps alongside verified hits #307](https://github.com/aaronspindler/pandect/pull/307) and [withdraw passages that depend on archived evidence #343](https://github.com/aaronspindler/pandect/pull/343) |
| [Can I ask about only these records? #96](https://github.com/aaronspindler/pandect/issues/96) | [Pin document extractions, message ranges and findings in Evidence chat #312](https://github.com/aaronspindler/pandect/pull/312) |
| [Which findings share an original? #204](https://github.com/aaronspindler/pandect/issues/204) | [Trace citations in the Investigation graph #311](https://github.com/aaronspindler/pandect/pull/311) |
| [Are these accounts independent? #101](https://github.com/aaronspindler/pandect/issues/101) | [Compare file checksums, shared wording and acquisition details #313](https://github.com/aaronspindler/pandect/pull/313) |
| [Which wording changed? #105](https://github.com/aaronspindler/pandect/issues/105) | [Open both native PDF passages #318](https://github.com/aaronspindler/pandect/pull/318) |
| [Which date does “next Tuesday” mean? #223](https://github.com/aaronspindler/pandect/issues/223) | [Review the source clock and dated correction in Chronology #317](https://github.com/aaronspindler/pandect/pull/317) |
| [Where did this value come from? #111](https://github.com/aaronspindler/pandect/issues/111) | [Locate cells in one native PDF statement layout #316](https://github.com/aaronspindler/pandect/pull/316) |
| [Was this charge repeated or replaced? #112](https://github.com/aaronspindler/pandect/issues/112) | [Reconcile reported rows without calculating totals #320](https://github.com/aaronspindler/pandect/pull/320) |
| [What did email extraction skip? #117](https://github.com/aaronspindler/pandect/issues/117) | [Inspect raw headers and skipped parts in one `.eml` file #321](https://github.com/aaronspindler/pandect/pull/321) |
| [Do the recordings or transcripts differ? #106](https://github.com/aaronspindler/pandect/issues/106) | [Compare audio bytes or two timed transcripts of one recording #319](https://github.com/aaronspindler/pandect/pull/319) |
| [What does this exhibit label say? #107](https://github.com/aaronspindler/pandect/issues/107) | [Decode QR values locally and mark the source region #324](https://github.com/aaronspindler/pandect/pull/324) |
| [Could these images share a source? #114](https://github.com/aaronspindler/pandect/issues/114) | [Compare two originals for visual reuse #333](https://github.com/aaronspindler/pandect/pull/333). [Version 2](analysis-extraction.md#generated-image-comparisons) found 96/120 previously missed small crops. Shared templates can match despite different text. |
| [Which record fits this identifier? #102](https://github.com/aaronspindler/pandect/issues/102) | [Review competing matches for one occurrence #314](https://github.com/aaronspindler/pandect/pull/314) |
| [Which imports assign one device to different vehicles? #104](https://github.com/aaronspindler/pandect/issues/104) | [Trace both decisions to the original import rows #315](https://github.com/aaronspindler/pandect/pull/315) |

Archiving queues removal of dependent search passages. The worker follows
references kept only in older findings and checks copies of those results.
It also checks reports that rely on evidence used to confirm when a message
in a screenshot was sent.

Upgrades do not start a bulk recheck. After upgrading the web app and workers,
check each case with previously archived exports, individual imported records
or screenshot sources. Finish or recover any
[earlier recheck](cloudflare-search.md#indexing-and-recovery). A case owner
or editor should then start a fresh run in
**Processing → Recheck and resync index**. Wait for completion and verify that
no removals remain pending.

Check citations in PDF comparison, the graph and Evidence chat with the
[shared browser tests #308](https://github.com/aaronspindler/pandect/pull/308).
Each link should open the correct source version and respect current access.

For [known writers #124](https://github.com/aaronspindler/pandect/issues/124),
the [classroom study](confirmed-writers-study.md) tested two groups of 12
writers. Search named the wrong writer on three whole drafts in the first
group and one in the second. Removing the writer produced the same errors.

### Evaluation still needed

- The [invoice revision study](analysis-extraction.md#invoice-revision-study)
  found three links in ten generated pairs. Defer PDF history and signature
  report import until multiple writers and supplied reports are qualified.
  Native text and the rendered page disagreed after a second update.
- For [plate readings #113](https://github.com/aaronspindler/pandect/issues/113),
  [the filter #327](https://github.com/aaronspindler/pandect/pull/327) excludes
  partial and ambiguous readings from new exact matches. The
  [generated checks](analysis-extraction.md#generated-plate-checks) used scripted
  readings. Live transcription accuracy remains untested.

### Reasons to defer 17 proposals

| Investigator question | What the study found |
| --- | --- |
| [Can OCR read handwriting? #73](https://github.com/aaronspindler/pandect/issues/73) | [Page preparation #322](https://github.com/aaronspindler/pandect/pull/322) used simulated writing. No live OCR model ran. |
| [Which label belongs to a cropped value? #118](https://github.com/aaronspindler/pandect/issues/118) | Two [screen layouts #331](https://github.com/aaronspindler/pandect/pull/331) gave identical OCR text even though the time moved between columns. |
| [Can labels find invoices faster? #121](https://github.com/aaronspindler/pandect/issues/121) | [Invoice ranking #326](https://github.com/aaronspindler/pandect/pull/326) required more page inspections than counting billing terms. |
| [Can I trust the translated meaning? #115](https://github.com/aaronspindler/pandect/issues/115) | [Scripted translations #334](https://github.com/aaronspindler/pandect/pull/334) included a reversed denial with an exact citation. |
| Can I find [alarms #108](https://github.com/aaronspindler/pandect/issues/108) or [speech #119](https://github.com/aaronspindler/pandect/issues/119) faster? | [Audio cues #323](https://github.com/aaronspindler/pandect/pull/323) missed three of six alarms and the quietest phrase. |
| Can I follow [speaker turns #120](https://github.com/aaronspindler/pandect/issues/120) or [match a reference voice #129](https://github.com/aaronspindler/pandect/issues/129)? | [Pitch comparisons #325](https://github.com/aaronspindler/pandect/pull/325) missed short turns and selected the wrong voice. |
| [Can I reopen a call at the cited frame? #127](https://github.com/aaronspindler/pandect/issues/127) | Using the nominal frame rate in the [timing trial #328](https://github.com/aaronspindler/pandect/pull/328) placed the flash 200 ms early. |
| Can I [group faces #109](https://github.com/aaronspindler/pandect/issues/109) or [compare face references #110](https://github.com/aaronspindler/pandect/issues/110)? | [Region checks #329](https://github.com/aaronspindler/pandect/pull/329) tested links and permissions on diagrams only. |
| [Can colour narrow a vehicle search? #116](https://github.com/aaronspindler/pandect/issues/116) | [Red patches #330](https://github.com/aaronspindler/pandect/pull/330) could point to a sign instead of the car. |
| [Which receipt image is easier to read? #126](https://github.com/aaronspindler/pandect/issues/126) | [A near-white pixel warning #337](https://github.com/aaronspindler/pandect/pull/337) broke two ties but corrected no wrong choices. Giving it priority reversed 16 correct choices. |
| [Which place resembles this photo? #128](https://github.com/aaronspindler/pandect/issues/128) | [Window spacing #338](https://github.com/aaronspindler/pandect/pull/338) added inspections without finding more matches. |
| [Which road did the vehicle take? #122](https://github.com/aaronspindler/pandect/issues/122) | [Two routes #335](https://github.com/aaronspindler/pandect/pull/335) fit the same sparse observations. |
| [Can I group similar writing? #123](https://github.com/aaronspindler/pandect/issues/123) | [Writing controls #332](https://github.com/aaronspindler/pandect/pull/332) produced two false pairs when no counterpart existed. |
| [Which signature merits comparison? #125](https://github.com/aaronspindler/pandect/issues/125) | On [generated marks #336](https://github.com/aaronspindler/pandect/pull/336), copies matched more often than varied examples. |
