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

## Which phone number should a reviewer open first?

Keep the current [Repeated identifiers](analysis.md#repeated-identifiers)
order. In the [offline trial](../core/analysis/tests/test_contact_frequency.py)
for [#399](https://github.com/aaronspindler/pandect/issues/399),
opening the least frequent number first helped at a reception desk and
delayed useful comparisons in a repeat-visit file. Neither order recovered
a link that the phone rule excluded.

### What one comparison shows

The fictional office register has twelve service slips. A separate filing
key says which belong together. The trial checks pairs of slips, leaving
each occurrence-to-person decision with its original reviewer.

| Slips | Phone after removing formatting | Account label | Reported unit | Filing key |
| --- | --- | --- | --- | --- |
| A and B | Same reception line, 8/12 | Harbour, 4/12 | East, 2/12 versus West, 1/12 | Separate |
| I and J | Same direct line, 2/12 | Harbour, 4/12 | Quay, 3/12 | Together |
| I and K | Direct line, 2/12 versus new line, 1/12 | Harbour, 4/12 versus Harbr, 1/12 | Quay, 3/12 | Together |
| D and L | Reception line, 8/12 versus missing | Gull, 2/12 | Missing versus East, 2/12 | Together |

Counts include every selected, active slip in the current case in the
denominator. A blank field contributes no match. The trial reads the saved
phone findings, preserves the international prefix and compares the other
two fields literally. It keeps each original and finding link. A known
repeat import counts once only when the fixture's slip letter and original
bytes agree. Identical contact fields alone never collapse two slips.

### Coverage and effort

Each selection of twelve slips has 66 possible pairs. The trial requires
the same nonempty phone number. The current page lists the largest groups
of originals first. For comparison the trial expands each group into
pairs in slip order. The alternative starts with the fewest distinct slips
sharing a number. The same identifier digest breaks ties in both orders.

| Selection | Candidates | True pairs missed by either order | False leads in first ten, current | False leads in first ten, rare first |
| --- | ---: | ---: | ---: | ---: |
| Office | 29 | 3 of 4 | 10 | 9 |
| Repeat visits | 13 | 1 of 11 | 0 | 3 |

At the office I and J move from 29th to first. K's number changed and L's
is absent. In the other register, five visits to one service file produce
ten related pairs. Three rarer lines put relatives with separate files,
a reassigned number and conflicting units ahead of those visits. Even an
exact match on all three fields occurs across separate family files.

Inspecting the slips in the first ten pairs required one group page in
either register with the current order. Rare first required two at the
office and four for visits. A keyboard replay in Chromium and WebKit
opened the actual groups and checked each required passage. Median times
over four runs per browser were 0.34–0.40 seconds in the current order,
0.68–0.79 for the office alternative and 1.29–1.54 for the visits
alternative. These measure navigation and rendering only. Machine load
affects the times.

Computing both orders together took five database queries per selection.
Median times for eleven local calls to `compare` after extraction were
25 milliseconds for the office and 29 for visits. A separate run with
`tracemalloc` showed peak Python allocations below 200 KiB. The
experiment covers twelve slips at a time. Each additional record on a
shared line produces another pair for every earlier record on that line.

A reimport can move a group up the current list. The distinct-slip count
and tie order stayed fixed. Archiving a source removed the pair and
changed the denominator. A second accessible case and an unselected slip
did not affect either order. Access withdrawal blocked a fresh comparison
and its source links. Accept, reject and unresolved decisions kept their
reviewers and did not affect the trial.

These examples are small. Ten pairs from one file are correlated, as are
household labels and shared numbers. Frequency measures the selection and
cannot establish identity, ownership or assignment at the time. There was
no consistent gain to justify fitting weights or adding Splink. Revisit the
order with independent filing keys and measured investigator reading time
on representative, authorized samples before changing the workflow.

## Then: targeted specialist tools

Visual or entity-linking additions to [sighting groups](analysis.md#sighting-groups)
need exact source anchors and reviewable comparisons.

- **Images and plates:** extend the [18-photograph comparison](analysis-extraction.md#photograph-comparisons)
  to representative case material, especially enlarged crops and shared
  templates. Improve supported plate conditions and retain ambiguous readings,
  source regions and alternatives. Similarity establishes neither the same
  capture nor owner/driver. Defer [HEIC still metadata](analysis-extraction.md#heic-still-trial)
  until a reader can distinguish a tag attached to the primary image from an
  unlinked tag with the same group name and value.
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

## Renewed contact in a call history

Keep [#227](https://github.com/aaronspindler/pandect/issues/227) in
[offline tests](../phone/tests/test_renewed_contact.py). A missing week can
produce the same apparent break as a genuine change. The
[call history import](evidence.md#call-history-csv-import) preserves records,
but the first and last calls cannot establish continuous reporting. Before
adding a check to Findings, require independent evidence of coverage, a
reviewable basis for identifying copies and tests on representative exports.

### Trial rule

`renewed-contact.v1` asks one question per reported number on one source line.
Use the importer's phone comparison key across both directions. Require calls
on at least three distinct UTC dates in 1–7 June 2026. Compare the last of
those calls with the **first** call for that number in 8–28 June. Break time
ties by original CSV row. Flag an elapsed interval of at least 14 full days.
No return means no candidate. The check describes recorded calls. It cannot
establish who used a number, whether a call connected or whether anyone
communicated another way.

The synthetic fixture declares the reporting days, expected row count and any
verified copies independently of the call times. Require all 28 days, an
unsampled export and 1–256 published, active telephone records from that
completed import. A missing or unusable row, unknown number, out-of-window
time or invalid copy reference makes coverage insufficient for the whole
comparison. Omit a copy only when the fixture points directly to an earlier
original and both raw rows agree. Keep every original.

### What the trial found

- Replaying the same saved import twice returned identical calculations,
  checksums and source links. Rows 3, 4 and 2 cover three baseline days.
  Row 5 copies row 4. Row 6 at noon on 21 June is exactly 14 days after
  row 2. A separate 15-day run returned no candidate.
- Keeping every other row removed the 14 June call and turned a seven-day
  interval into 14 days. Declared sampling, two missing reporting days,
  unknown coverage and an incomplete row count each stopped the comparison.
  Incorrectly declaring that sample complete produced a false lead.
- In a separate sensitivity check, we imported each of the 70 four-row
  subsets of the calls at noon on 1, 2, 4, 5, 7, 14, 21 and 25 June.
  The rule returned 20 false leads when told each subset was complete.
  Declaring sampling or supplying the original count of eight stopped all
  70 comparisons in each trial.
- Among 100 numbers, 96 lacked enough baseline days and three returned too
  soon, including one a second below the threshold. Only the intended
  candidate remained. These examples do not estimate field accuracy.

Run the checked-in scenarios with model routes disabled in the
[disposable test environment](validation.md#local-checks). The command
checks the alternating sample. The separate 70-subset trial above used
every four-row combination in its place.

```sh
uv run --locked --env-file .env python manage.py test --settings=config.tests.settings phone.tests.test_renewed_contact
```

## Conditional research backlog

Population-specific calibration of [pairwise authorship comparisons](pair-authorship.md),
reference-voice and handwriting/signature comparison, visual landmark
inference, manipulation triage and video need a concrete use, suitable evaluation
material, compatible processing and useful abstention. They should not delay
source linking.

The [dashcam timing trial](vehicle-location-imports.md#dashcam-timing-trial)
reopened four GPS intervals using known synchronization cues. Keep it
separate from the [call recording trial](video-timing-study.md). Both need
independent recordings and timing checks before product use.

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

## Reporting gaps in one vehicle export

Defer automatic shared-gap alerts for
[#396](https://github.com/aaronspindler/pandect/issues/396). Comparing the
rows together helped distinguish a common gap from a single quiet stream.
An error of two minutes on one clock could still hide the only observation
inside the hour. Keep the comparison in
[offline tests](../geo/tests/test_reporting_gaps.py) until independent
clock checks, collection records and representative exports are available.

### Reading the six histories

The trial asks whether all six streams missed every expected report **inside**
14:10–15:10 UTC on 16 September 2026. Select S7 and five peers from one
[completed import](vehicle-location-imports.md#import-workflow). In the
resumed example, CSV rows 3 and 4 bracket the hour for S7. Rows 7–8, 11–12,
15–16, 19–20 and 23–24 bracket it for the other five. Each row retains the
vehicle, reported serial, checksum and source number. Use **Created Time**
in the export timezone. Keep **Received Time** separate. In the Toronto
example, 10:10 local is 14:10 UTC and the receipt arrives at 15:45 UTC.

`reporting-gap.v1` uses six distinct assignments and at most 96 active
observations. An unfinished import, possible copies or missing active rows
stop the comparison. It reads the whole selected batch regardless of display
filters. An identical acquisition or another feed with matching times
contributes no peers. A synthetic recorder log identifies the batch, file
digest and timezone, and supplies the window, expected intervals, clock
exceptions and any documented outage independently of the observations.

For each stream, keep the last row at or before the start, all rows inside
and the first at or after the end. Require both endpoints at the selected
times for S7. Compare exact endpoints for peers with a second rule allowing
up to one minute **outside** either boundary. Never drop an interior row.
All six clocks must be usable and the expected interval must be known,
positive and at most 20 minutes. Show the reason for each exclusion. A
missing boundary or uncertain clock leaves the shared comparison open.

Zero retained rows alone leaves coverage unknown. A log ending at 14:10 and
six matching last rows support an export cutoff. An explicit outage entry
for the hour supports a reported outage unless a row contradicts it. Neither
the endpoint pair nor the absence of records establishes continuous coverage,
a stop, a route, concealment or recorder failure.

### Comparing the decisions

The eight labelled exports include three shared gaps. All six streams resume
after a gap, the log also reports an outage, or one peer brackets the gap by
an extra minute on each side. Controls cover one quiet stream, three quiet
streams, the export ending, a report halfway through the hour on every stream
and hourly reporting with no interior row due.

| Review rule | Shared gaps found | False alerts | Shared gaps missed |
| --- | ---: | ---: | ---: |
| Every [vehicle report](analysis.md#reports-and-search) has an interval of at least 30 minutes | 3/3 | 2/5 | 0 |
| Inspect each report for a bracketed hour with no interior observations | 3/3 | 1/5 | 0 |
| Align rows with the recorder log and require exact boundaries | 2/3 | 0/5 | 1 |
| Allow one minute for peers | 3/3 | 0/5 | 0 |

The first two rules simulate reviewing separate reports. Pandect currently
flags individual intervals. In a local replay after warm-up, the median
scripted review took 95 ms for six reports, 9.6 ms for exact alignment and
9.0 ms with one minute allowed. Each path ran eight times per export, alternating
order. These times cover database reads and scripted decisions. Human review
time and field accuracy remain unmeasured.

A separate sweep shifted both endpoints outward by one minute for each
subset of the five peers. The exact rule detected 1 of 32 shared gaps.
The wider rule detected all 32 and raised no alert in 32 repeats with a peer
report at 14:11. With S12 two minutes fast, however, a 15:09 report read
15:11. Trusting the clock produced a false alert. Marking it uncertain left
five eligible streams and withheld the alert. Preserve both clocks and check
the recorder before interpreting the gap.

Run the eight scenarios, clock counterexample and access checks in a
[disposable test environment](validation.md#local-checks).

```sh
uv run --locked --env-file .env python manage.py test --settings=config.tests.settings geo.tests.test_reporting_gaps
```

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
