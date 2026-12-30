# Case analysis and extraction

New evidence queues [applicable checks](#retained-processing). Owners and
editors can start and cancel work.
Viewers inspect originals and results. Case permissions apply to workers,
search, downloads and playback. See the
[interface guide](interface-design.md#case-overview-processing-and-additional-analysis)
for navigation.

- [Review findings](#findings-and-related-records), [compare identifiers](#repeated-identifiers),
  [review relationships](#narrative-relationships) or [connect sightings](#sighting-groups).
- [Ask a question in Evidence chat](#evidence-chat).
- [Browse reports](#reports-and-search), [inspect a saved run](#inspecting-run-results)
  or [choose a method](#supported-operation-guides).
- [Configure model processing](#external-ai-configuration) and check
  [limits and recovery](#limits-retention-and-recovery).

## Findings and related records

**Case overview → Latest records** previews up to three findings from the 40 most
recent eligible runs with published results. The preview uses the result's save
time and keeps the latest result per method and source or attachment.
For automatic message leads, the saved comparison set determines which runs
replace earlier results. Checks with no visible findings leave room for other
results in the preview.
Unavailable sources, weak plate readings and timing-only findings are excluded.
When the default catalogue has visible findings, **Review top findings** opens
them sorted by value. **Findings** always opens the catalogue in its default
order. **Processing** shows pending checks, results and run history, including
checks with no findings.
For saved possible trips, use [Trips and the investigation map](maps.md).

Findings surface source-backed observations and comparisons that warrant review.
Routine address normalization, export sort order, coverage-only location checks,
and technical file diagnostics stay in **Processing**. Open the saved run there
to review [geocode candidates](analysis-locations.md#geocoding-configuration-and-estimate-selection),
routine [map lookup results](analysis-geographic-context.md#what-a-result-means),
and lookup coverage or failures. Existing links and Important marks for these
entries still open the exact saved result. Ordinary extracted text remains
searchable. Date mentions are available in **Chronology**, and inferred message
groupings in **Conversations**.

When a saved finding leaves a gap, owners and editors can choose
**Start a follow-up** to [assign the check](cases.md#follow-ups). The
follow-up cites the exact finding. Opening a proposal leaves the assignment
and any finding review unchanged.

**Character offsets** in a finding or saved example use the retained range.
The first character starts at zero and the end is excluded. Offsets 0–7 refer
to the first seven characters. The **Characters** label in exact search results
gives the same range as positions 1–7, including both ends.

Review [image metadata and OCR](analysis-extraction.md#reviewing-image-metadata-and-ocr)
in **Processing** or the evidence's **Analysis history**. OCR text remains
searchable in case search.

### Filter and sort findings

**Browse all findings** filters retained labels, text and values locally,
including matches inside words. **Result history** controls whether earlier
runs take part. Combine the query with method, evidence type, exact evidence
or person. Pages contain 25 findings. Person
filters use linked locations and cited communication participants. The evidence
reader opens the exact-source filter. **Open cited passage** checks the saved
finding and its original text, message or supplied call transcript. Pandect
reads the cited original on demand and highlights a single verified range.
Saved quotations must match the wording at that position. If it cannot verify
one range, the reader explains why there is no highlight.
**View cited evidence** opens the full citations,
including multiple sources and extraction versions. A row with one cited
message or observation can also link directly to its conversation or trip.
From the finding, original, linked conversation or trip, **Back to findings**
restores the search, sort, filters, page and row.
When you follow a citation to compare sources or choose an address estimate,
the return link stays available after you save a decision.
**Mark important** saves the exact result in [Important](cases.md#important-items).
The Important label follows that result and item in Findings and the evidence reader.

Choose **Sort by → Highest value first** to rank the entire filtered list before
pagination. Possible conflicts between direct accounts, explicit secrecy requests
and coordinated accounts rise to the top. Concrete leads from other evidence,
such as an identifier in two different originals, can outrank a standalone
“Call me instead” hint. Each reason describes what to check in the cited
evidence. Returning from a finding restores the selected sort.
Use **Clear filters and sort** to restore the default order and clear the
advanced filters.
Sorting works on saved findings with external services off. See
[automatic message leads](analysis-communications.md#automatic-message-leads)
for what triggers new analysis.

### Which results appear in Findings

The newest requested successful equivalent run supersedes earlier findings
before filters apply, even if it found nothing. Equivalence includes method
version, execution settings, meaningful parameters, and ordered source versions
and hashes. **Result history → All saved results** opens earlier results.
Findings that depend on an archived original stay hidden until it is restored.
Changed or missing sources show unavailable rows without finding content.
The rebuildable finding projection stores catalogue visibility. Upgrades and
case transfers classify older projections without changing saved results.

Evidence-specific finding lists rank distinct observations before repeats and
preserve each original link. Promoted findings explain the next review step,
such as checking a native reply, matching identifier or uncertain speech
interval.
Identifier promotion checks up to 64 keys with two to five active originals or
attachments and at least two different content hashes. Other findings remain in
the list. **Message details** can check an individual message when its page
exceeds the identifier lookup limit.

New timing-only, lexical-only and broad AI topic links stay in the saved run.
Timing-only items are hidden by default, including qualifying historical
catalogue rows. **Show all findings** reveals those rows where available and
keeps other filters. Exact links open the saved item. Qualifying native replies,
cited AI suggestions and unknown historical formats remain eligible for the
catalogue. See the [session and exchange rules](analysis-communications.md#conversation-sessions-and-interaction).

New claim and semantic-link findings require a supported suggestion type and
substantive citations. Claims need a specific quoted event or action. Reference
and shared-event links need independent sources naming the same target, with at
least two distinct English content words or an alphanumeric identifier. A short
answer can qualify alongside a substantive cited question. Vague, hedged and
duplicate suggestions stay in Processing. Explicit corrections surface through
claims analysis and remain context in exchange comparisons. Exact quotations
establish source wording. Interpretations still require review.

Message timing, writing measurements and comparison intervals, keywords and
topics, and session summaries remain in **Processing** and downloads.
Complete and partial transcripts remain searchable. A timed speech finding
shows its playback interval and model uncertainty.

### Investigation graph

Open **Investigation graph** in the case navigation to see which findings cite
the same original. Each page checks up to six current findings and shows up to three
citations per finding at a time. An original or call attachment appears once
on the page even when several findings cite it. Matching names or checksums
alone do not combine records.

Turn on **Show suggested leads** to include unreviewed AI suggestions and
unresolved [narrative relationships](#narrative-relationships). Accepted
relationships appear with either setting. Rejected ones stay out of the graph.
The same rule applies before pagination, shared-original comparisons and group
counts. Changing the setting clears the current selection. A replay of the same
suggestion at the same passage keeps its review and counts once.

Read the quotation and qualification beside the review status. Accepting a
lead about “Morgan denied meeting Robin” keeps the denial. Acceptance does
not establish a meeting or identify either person. Only separately saved
links count toward a case person’s group. Use **Review relationship** to
check or change the decision, or **View relationship** with viewer access.
**Back to graph** returns to the filtered findings. A changed or unavailable
passage cannot contribute a link.

Select a finding to highlight its displayed sources and inspect the citation.
Both the finding link and the citation flag **Low OCR score** when a saved
plate reading has a low word score. Check the text against the original image.
The graph outlines a single region in its saved orientation. For plate and OCR
readings this can differ from the camera rotation in the full image reader.
Multiple regions or an unknown orientation leave the preview unmarked.
**Next source** and **Previous source** reach further citations. Use **Open
original** for the full reader, then **Back to graph** to return to the same
page and selected link. **Close citation** returns to that link in the compact
list, or the first link for the same finding when the source is beyond the first three. These links work with a keyboard and without JavaScript.

The graph checks the saved identities and checksums of all required inputs,
including those outside the page. An invalid reference withholds the finding.
Opening a citation checks the selected file’s size and SHA-256 up to the
[16 MiB preview limit](original-previews.md). Larger files keep the link to
the original reader and show that their bytes were not checked in the graph.
An unreadable or changed file leaves the saved citation visible with **Retry
source**. Browsing starts no analysis or hosted search.

With JavaScript, the graph checks for changes when the case updates or
you return to the tab. A first result or a new link on an existing branch
can appear in place. If the results would move or a focused citation link
would disappear, choose **Show updated results**. The same choice appears
when you are working in the source reader or comparison form. This
checks the case again and follows the selected citation or focused original
to its current page. Open checksum details and checked findings carry over.
If graph refreshes pause after repeated failures, access checks continue
through the case stream or a status poll. **Retry updates** resumes graph
refreshes. Without JavaScript, follow a graph link or reload to check again.

If the selected finding is superseded, its source is archived or the open
group disappears, the graph clears the unavailable selection and explains
the change. A change in case access clears the private page.

#### Shared originals

Open **Shared originals** and select two to 24 findings. **Previous** and
**Next** carry choices between finding pages. **Compare findings** checks
the full selection, including citations beyond the first three per finding.
It puts originals cited by multiple selected findings first. The totals
cover every results page. Multiple references from one finding count once
for that original. Choose a citation to inspect its precise version,
passage, region or row, then **Back to shared originals** to return.
When one source has several cited passages, follow each character range,
extraction row or recording interval under **Cited passages**. These links
are paged in groups of six. **Back to graph** returns to the same group of
passages. A message lead must match its first quotation and every cited
message range before it can contribute to the comparison.

A file and a passage extracted from it refer to one original. A call and
its additions have separate identities. Separate acquisitions keep separate
links even when a checksum matches elsewhere in the selection. **Matching
checksum** flags possible copies across all pages. It compares retained
checksums, including the audio digest for a recording. A source count cannot
establish independent accounts. This check does not inspect email parts or
infer dependencies from similar wording. Use source comparison for separate
review. An unavailable citation blocks the comparison. Choose current findings
again if access, source eligibility or the latest run changes.

#### Graph handoffs

Only owners and editors can preview and save a new selection. Under
**Shared originals**, select one to 24 findings and choose **Preview handoff**.
Open a finding to check its evidence. Review the source references and JSON
before **Save version**. Anyone with current case access can open **Saved
handoffs**, compare versions and download the HTML relationship table or
JSON manifest. Store both files privately. They identify a case and specific
records. Neither grants access.

By default, the selection includes derived findings with accepted, rejected,
unresolved or unreviewed decisions. Only accepted AI suggestions qualify.
**Accepted decisions only** narrows both kinds to accepted items. **Held**
counts available findings outside the filter and shows how many are AI
suggestions. Their contents and identifiers stay out of the files.
Changing a selection restores **Show suggested leads** when needed.
An exact replay of a narrative relationship uses the original review.
The handoff omits the quoted passage.
A shared original has citations from at least two
included findings. Each acquisition counts once, with a separate identity for
each call attachment.

Pandect checks current case access, retained inputs, citations and original file
checksums before showing or downloading links. It checks serialized calls
and observations against their retained hashes too. After acquiring the case
lock, Pandect reloads the account, membership and case activity before saving
or downloading. It skips an entire finding if a required source is archived,
missing, changed or inaccessible. These omissions
have no labels, links or counts, even in older versions. A stale confirmation
requires another preview. Choose fewer findings for selections exceeding 100
links or 256 KiB of JSON. Each request checks up to 16 MiB of original files,
including both sides of a comparison.

`pandect-graph-v1` contains the case and selection UUIDs, version number,
accepted-only filter, coverage and links. Each `cites` link goes from a
finding to an original. It identifies the run, result, finding, method, source
and original, with the decision at save, AI or derived origin, SHA-256 and
any attachment, audio digest, extraction or supported position. Positions
can identify character ranges, pages, image regions, time intervals and
import rows. Each `extraction_ranges` entry pairs offsets in the extraction
with `original_anchors` for the corresponding original page, image region or
recording interval. An empty list means the original position is unavailable.
Each finding can have up to 1,000 positions, including extraction ranges
and their original positions. Files omit evidence contents, filenames,
comments, credentials and provider settings.

Use **Choose findings for a new version** on the latest version to revise the
same selection. **Compare versions** follows the idea of
[historical views in LemonGraph](https://github.com/NationalSecurityAgency/lemongraph#features).
Pandect keeps reference fingerprints and decisions in its own case database.
Both versions use currently verifiable references before any totals or
differences are computed. When filters differ, compare accepted findings in
both. Links, citations and decisions have separate change lists. A corrected
citation can replace another only when reprocessing explicitly links the
runs and the same operation and original identify one unique pair. Otherwise
the comparison shows additions and removals. Each review appears once,
including when a finding cites several originals. A split or merge of
findings keeps separate decisions.

Use [case transfer](cases.md#transfer-a-case) to move original evidence.
Graph versions stay on the source installation. Pandect has no manifest
import. A destination preview needs an investigator's handoff example and
verified mapping of the transferred references first.

#### Case groups and group list

Use **Case groups** for a branching view or **Group list** for compact rows.
Both use the same active originals and current, visible findings as the
citation reader. Pandect checks findings across all pages in batches. The
total counts an original once, even if several findings cite it or you can
open it through multiple groups. A citation to an attachment counts toward
its parent call. **Inspect citation** opens a specific verified reference.
**Back to group** returns to the same original, date and page, even after
you switch sources, retry a citation or return from the original reader.

- **Conversations** includes direct person pairs across channels and separate
  imported conversations. Instagram threads use their saved identity across
  JSON pages. Other imports keep named sessions and native threads separate
  within their source export. Long session names are shortened for display.
  Grouping uses the entire name. The same label in two exports never merges them.
- **Vehicles** includes active reported observations outside trips. Open the
  observation or follow **Source row** to the retained import review.
  A linked [miTrail GPS position](vehicle-location-imports.md#link-a-mitrail-detailed-history-export)
  keeps its separate CSV row and original.
- **People** counts recorded communication roles, person observations and
  explicit writing attributions. Multiple attributed passages in one original
  count once per person. People and vehicles with no active originals stay
  selectable and show zero.
- **Places** keeps each observation and each investigator
  assertion separate, even at identical coordinates. An address estimate
  used in a finding is labelled separately from a reported position.
- **Unlinked** groups remaining active items by evidence type. Visible
  citations, saved participant links and conversation or vehicle sources
  take originals out of this list. Messages stay with their conversation.

Open a conversation or vehicle to see dates first. Recorded instants use
your display timezone. Date-only messages keep their source day. An hour or
minute stays at the supplied precision, including compact timestamps. The
graph flags offsets that disagree with the export timezone. Estimated times
are labelled. **Unknown date** keeps unplaced originals accessible.
Original and cited counts are distinct from the grouped message count.
[Transcript copy and match rules](evidence.md#reading-conversations) govern
person pairs. Each original keeps its own date, so a match across days can
appear on both days while counting once in the conversation. Open individual
originals to inspect their citations, even when the transcript groups them.
For a message with more than three exports, **More export references** opens
its full paged source history.

Each view shows up to 25 groups, dates or originals per page. Back links
restore the relevant page. A grouped message can span pages or dates. Its
label shows how many of its originals appear on this page. Counts reflect
the current case and can change with review, archival or new evidence.

Pandect checks citation eligibility locally in batches and counts dates and
participant roles in PostgreSQL. Shared originals and both group views share a three-second query
budget and limits of 36 requests per account, 72 per case and 144 per
installation each minute. Each request supports up to 10,000 current findings,
distinct cited originals, entries in a roster or group list, and grouped
message members per conversation. Conversation groups allow 4 MiB of UTF-8
session names and native thread IDs in total, counted once per distinct
group in each export. A session name over the import limit of 131,072
characters also stops grouping. Shared originals checks up to 10,000
citations in the selected findings. Ordinary originals can exceed that number.
If grouping exceeds a limit, Pandect withholds the totals and offers
**Finding citations**. After a processing limit, the same account can try
grouping that case again in one minute.

### Repeated identifiers

**Findings → Repeated identifiers** groups exact candidate emails, phones,
URLs, bare domains, explicit identifiers and [eligible single-line plate
readings](analysis-extraction.md#vehicle-plate-candidates). Normalization
preserves email local-part and identifier case, phone international-prefix
status and URL paths. Domains and hosts use lowercase, and plates use uppercase
ASCII letters and digits. URLs and domains stay separate. Counts combine repeat
analyses of the same original or attachment. Matching hashes flag possible
copies. Opening a group validates its current-page sources and discloses
unavailable records or partial coverage. For an exact match in an original
text, message or supplied call transcript, the comparison quotes nearby wording
and highlights the match. Ellipses indicate omitted text. Reported sender,
message time or date, call time and collection time are labeled separately when
known. A supplied transcript identifies its attachment, even when a call has
several. **View in conversation** opens a cited direct message in context.
**Back to comparison** returns from the original, finding or conversation to
the same group, filters, page and row. **Back to repeated identifiers** returns
to the group on the filtered list page, even after paging through occurrences.
If the list has shortened, it opens the last available page.
Extraction can stop at 2,000 occurrences. A match establishes shared wording
and leaves identity, ownership and source independence open.

Earlier extractions could read the digits in a CVE as a phone number. If a
saved phone starts at the first digit of a CVE in the same source and result,
Pandect excludes it from comparisons, ranking boosts and link review. The
original finding remains in history. [Run the current check](analysis-communications.md#supported-text-operations)
to recover numbers missed beside a CVE.

**Possible links** compares each cited phone or email with reported contact
details in [People](people.md). Explicit identifiers match whole, case-sensitive
[vehicle plates or VINs](vehicles.md) and [reported usernames](people.md#social-accounts).
The comparison runs locally, uses the displayed normalization and requires an
exact position in the original or saved extraction. It shows the first ten
matching case records and withholds review when more match. Names, narrative
leads and other accepted links never supply a match.

With **Latest results**, owners and editors can **Accept link**, **Reject
link** or **Mark unresolved** separately for each occurrence and record.
Check competing records and the date of the passage, especially for shared
accounts or reassigned numbers. A decision leaves the original and case
records unchanged. A changed passage, matching record or intervening decision
requires a fresh review. **Link review history** lets all case members open
the saved support, alternatives, reviewer and time for each decision.
Archived or changed sources withhold that snapshot until they can be verified.

For a reassigned number or shared account, compare
[dated assignments at an image event](chronology.md#check-assignments-at-an-image-event)
before drawing conclusions from a present-day match.

### Narrative relationships

Open **Findings → Narrative relationships** or follow the link from
**Repeated identifiers**. Check each
[suggested relationship](analysis-communications.md#suggest-narrative-relationships)
against its quotation. Choose **Open source** to read the surrounding passage.
Owners and editors can accept, reject or mark a lead unresolved. Saving a
decision returns you to that row. From a graph citation, the reader opens
just that relationship. Choose **All relationships** to see the full list.

Check the latest reviewer and time before changing a decision. If another
review arrives first, Pandect keeps it and asks you to review it again.
When decisions for the same item share a timestamp, the smallest review UUID
takes precedence, as it does for geographic review.

### Sighting groups

Open **Case overview → Sighting groups**. Owners and editors choose one anchor
observation or image region, one to 12 direct connections, and up to 12
supporting and 12 contrary records. Viewers can inspect the proposal and
review history.

Use the linked person or vehicle and the observed time to distinguish
locations with the same title. An image shows its collection time. If a
time is missing, a short record ID helps identify the source. **Back to
anchor observations** restores the search and page locally.

Use **Inspect record** to read a possible supporting or contrary record in
a separate tab before choosing its role. Case search identifies a proposal by
its cited anchor when available. Search and Evidence chat open the proposal
directly. Saved
connections show observation times from their verified sources. A short
record ID distinguishes locations with missing times. From a cited original,
choose **Back to sighting group**. After reviewing a proposal you can
return to the person, findings list or local case search that led you there,
even if another investigator recorded a decision while you were reviewing it.
If the review changed, your decision stays unsaved. **Check the latest
decision** takes you to the expanded history.

Connections use the reported person or vehicle on location records, exact
normalized plate candidates, or retained spatial group and co-location
findings. They preserve source observations, regions, competing plate readings,
copy warnings, tolerances and position sources. Each connection applies to one
pair and leaves identity and shared events unresolved. Decisions belong to the
proposal. Overlapping proposals can keep separate decisions.

A current proposal **Accepted for review** can appear under
[Saved comparisons](analysis-extraction.md#review-a-saved-image-pair) on
either image. This requires one direct connection between two images, two
visible plate readings and both retained source previews. Inspect the
rectangles in the saved pixel order before EXIF rotation. The individual
readings still link to their exact crops and methods. A sighting decision
does not establish that the images share pixels or depict the same vehicle.

Saving and reviewing use local records. Superseded inputs leave a historical
proposal with review closed. Archived, missing or changed originals withhold
the result and download. Restoring an archived original can make the result
available after verification. Start a new proposal to use newer comparisons.

## Evidence chat

On a saved reply, **Start a follow-up from this original** opens a
[case follow-up](cases.md#follow-ups) for an eligible cited original.
The investigator confirms the gap and chooses who should check it.

A verified owner or editor can ask a question when the Cloudflare destinations
are configured and external services are enabled. Open **Evidence chat** in the
case navigation. Write a question or choose an example to find passages, trace
a timeline, or compare accounts. An example opens in the question box for
editing. **Send** shares the question with current case members and starts the
investigation. The composer identifies the external destination before sending.
Once a reply is ready, **Question ideas** offers follow-ups about its sources
and uncertainty.

Evidence chat saves the question, cutoff, scope and processing coverage
at submission. For an ordinary question, Pandect searches exact wording
locally and requests related passages from the private Cloudflare index
when available. The investigation Agent follows leads,
opens the original passages and uses the case's configured model through AI
Gateway. Published claims link to quotations in eligible sources. Case search
and Evidence chat include eligible AI suggestions saved only in reports, such
as topic proposals, session summaries and unresolved leads. They link to the
saved detail and label unreviewed suggestions as hypotheses. These report
details stay out of ordinary Findings lists.

For a question such as “How many messages mention the airport?”, Pandect shows
the inferred term **airport**, counts matching message bodies and reports the
number of occurrences. Counts use local text and disclose gaps in coverage.
Related passages appear separately. Choose **View all exact matches** to check
the records, or edit the term and choose **Search locally**. Both actions keep
the query in Pandect and preserve the original date filters and time zone.

Use **Review scope** to review all eligible evidence or only eligible messages.
The recorded question includes the corresponding **Full review:** or
**Review all messages:** prefix. The 2,000-character question limit includes
the prefix. Typed prefixes work the same way. Direct
structured counts and requests to find an exact quoted term in every record
also specify a complete review. With either scope, Pandect still counts
recorded fields and checks literal matches without model interpretation.
A dated count uses the local calendar date in the timezone saved with the
question, including repeated hours across midnight. Records with no known
time and imported date-only messages count as gaps for these questions.
A message-only scope paired with a count of another record type, an
unrecognized type or an invalid date asks for clarification first.
Complete reviews enumerate the eligible records, can send excerpts in multiple
requests, and track reviewed entries and gaps. If a bounded search cannot answer
a population-wide question, **Prepare a full review** restores the question with
the wider scope selected. Check the scope and destination before choosing **Send**.
Queued and failed checks leave Chat available.

**Retry question** resumes the most recent failed turn when the thread is
idle, the original requester remains eligible and the execution settings and
scope still match. **Ask again** prepares an editable follow-up using the saved
question, including any explicit review prefix. Review the current destination
and select **Send** to start a new turn. Processing keeps superseded failures
in **History** and counts only current stopped conversations under **Failed**.

Case members can read published replies and open their sources while external processing
is disabled. Changed or archived sources can withhold a reply. Updating a dated
answer creates a linked turn with a fresh cutoff. An investigator can approve a
proposed native PDF extraction and resume the original question against the same
cutoff. The approved result carries its own publication time.

See the [Cloudflare investigation Worker guide](cloudflare-agent.md) for the
private callback, worker configuration, budgets and interrupted-delivery recovery.

### Choose evidence for a new chat

Beside **Review scope**, select **Choose evidence**. Pick current document
extractions (native text or OCR), saved sessions, findings or a combination.
For a session, the first and last message numbers include both endpoints in
the original saved order. Raw files and attachments are excluded.
Finding choices distinguish **AI suggestion**, **Derived finding** and
**Address estimate**. Use the cited original and short version ID to tell
similar findings apart across pages, during review and in the saved chat.
Check partial coverage before including an extraction or finding.

Choose up to eight items covering at most 64 passages, messages and findings
and 64,000 characters including source details. Each derived result can have
up to 64 inputs. Narrow a long session with the message fields. Duplicate
entries, overlapping ranges or unreadable selections stop the review.

Enter a question and choose **Review selection**, or choose **Prepare a
summary** for an editable draft. Check the source links, versions, ranges,
partial coverage and model destination. **Send** starts a shared chat. The
Agent reviews the selected text in batches. The narrative uses up to eight
representative quotations. Only claims that pass citation and support checks
appear in the narrative. Pandect supplies any suggested next check. Open the
reply for cited matches and coverage gaps even when no claim passes.
A match can support, contradict or qualify an answer. For example, a later
message can change an earlier plan, and two accounts can mention the same
name while leaving the person's identity unresolved.
Findings remain attributed to their analysis and can share an original with
other selected items.

Follow-ups, **Retry question** and **Run again with selected evidence** keep
the same versions. Write each question in full because earlier replies stay
out of the request. Start a new chat to change the selection, use a search
filter, count records or review a wider population. A superseded extraction
or finding needs a new selection for further processing. Saved replies stay
readable while their sources can still be verified.

## Reports and search

The Evidence text filter searches active material locally, with one row per
source record and a link to the matching passage. **Search this case** also
offers [related results](cloudflare-search.md) across eligible case material.
If a list filter reaches its local scan limit, use **Search this case** to
check the wording across the full set of eligible records.
Findings lists validate retained source metadata. When evidence uses R2, opening
an original checks its availability in object storage.

Reports cover calls, trips, location coverage and receipt delays, speed and
heading, and exact byte duplicates. They use active evidence. Saved trips build
in background chunks. Current-field reports stream matching rows in batches of
up to 500. Source lists show 25 per page, with separate pagination for participant
pairs. Totals, exact medians, duplicate counts and adjacent comparisons cover
the full selection. Location coverage and speed reports support up to 10,000
selected observations. Choose a vehicle or shorter dates for larger histories.
These report requests share database time and per-minute admission limits.
Call duplication uses the audio-byte hash. Unknowns and time
exclusions remain visible. Times use the account timezone with explicit UTC
labels for hourly analysis.

### Check source independence

Use **Case overview → Analyze evidence → Check source independence** before
counting several accounts as corroboration. Choose two to eight active
originals. Select a saved extraction to check both the original file and
its wording. For a call, select a recording, supplied transcript or saved
transcription. Choose only one version of each original or call addition.

The local check shows matching file groups first, then shared passages and
the remaining pairs. File matches use the same SHA-256 checksums as the
exact-byte report, including recording bytes for call additions. This
comparison and its source search run locally. New comparison reports stay
out of hosted search and Evidence chat.

Each text needs 8–5,000 words or numbers. The selection can contain up to
100,000 characters. Check the counts of compared and skipped pairs. A file
without a selected extraction still participates in the byte comparison.
Partial extractions can omit material.

Version 2 also checks for edits throughout a long account. For example,
replacing every seventh word can leave no eight-word passage intact.
**Ordered token alignment** measures how much of the two texts occurs in
the same order. At 85% or above, **Whole texts** compares the full selected
texts. Below 85%, **Shared passage only** compares the longest run of at
least eight matching words or numbers and its adjoining punctuation.
A template or quotation can explain that match. See the
[comparison rules and test cases](analysis-communications.md#long-documents-and-literal-differences).

Open **View differences** on a pair. Read both versions of each change,
including punctuation, amounts, units and missing words. **No text at
offset** marks an empty position in that version. Open the adjacent
context, original passage or selected extraction entry. **Back to
difference** returns to that row. The download lists each difference as
the first source’s start and end followed by the second source’s start
and end. These character offsets count from zero and exclude the end.
For an extraction, each successive entry starts after a joining newline.

Open a pair to inspect its originals, collection details and any available
primary message export row. The comparison keeps the reported source and
collection time at processing. **Review pair** lets owners and editors
accept a shared source, reject it or leave it unresolved. Give the reason,
including any reported common source or contrary evidence. Viewers can
inspect decisions, reviewers and earlier reasons. A rejected link, missing
match, chain or cycle never establishes independent support.

Decisions apply to the selected pair in that result. A newer equivalent
comparison closes review on the earlier version and starts with no decisions.
Version 1 decisions and reasons remain readable. An accepted earlier review
can still warn about a matching claim. A new decision applies to its own
comparison. Archiving or losing an input withholds the result and download.
Version 2 checks the selected extraction’s text, order and anchors again
at processing, retry and review. The download contains the original
comparison. Open the saved result for review history.

## Retained processing

New uploads, manual records and call additions queue background checks.
Duplicate submissions recover the existing evidence and batch. Import
processing depends on what was published.

- [Message CSV](analysis-communications.md#message-csv-imports),
  [HTML](analysis-communications.md#message-html-imports) and
  [screenshot reviews](analysis-communications.md#message-screenshot-imports)
  queue checks for newly retained messages.
- [Instagram](analysis-communications.md#instagram-message-imports) queues image
  checks for new photos. New messages can trigger the separately enabled
  [message lead and daily report workflows](cases.md#conversation-reporting-timezone).
- [Call history](evidence.md#call-history-csv-import) queues checks for new calls
  with both participants confirmed.
- [Vehicle imports](vehicle-location-imports.md#checking-published-observations)
  queue checks for new observations.

Model checks use the configured route when [external services](cases.md#external-ai-and-hosted-search)
are enabled. Checks can include bounded relevant active case history. Extraction
follow-ups use the exact saved extraction version.

For a single original, repeated-wording checks may send up to eight words
from the source to the case's Cloudflare AI Search index to find earlier
text or messages. The worker skips this lookup if the case setting or search
destination changed, or if an older queued batch lacks the destination
confirmation. Local checks continue.

Individual submissions use shared limits of 64 queued or running checks per
account, 100 per case, and 1,000 per installation. An account can start 500
checks per UTC day. Reopening an existing submission uses its original run.
Investigator-requested batches have separate limits of 16 pending preparations
per account, 24 per case, and 128 per installation, with 100 starts per account
per UTC day.
Retained processing prepares bounded pages and defers the next page while the
queue is at capacity. Evidence intake can retain originals while preparation
waits. A batch counts unavailable sources and keeps up to 100 preparation
errors for review. Material over the input limit is reported separately from
an unavailable original.

**Processing** separates **Needs review**, **Waiting**, **Processing**, **Finished**
and **Failed**. Finished work includes partial checks, unsupported inputs and
preparation that queued further work. **Recently prepared work** lists these
batches. **History** loads the paginated records on demand. Private Instagram
drafts, work in progress, failed publications and links to recently published
threads are visible in Processing to the requesting editor. A selected
analysis shows its method and whether saved runs used
local or external processing. Open a batch for its checks
and preparation, including follow-ups.
**Retry eligible failed checks** queues eligible failures. **Acknowledge missing
coverage** records who reviewed an individual failure and when. Acknowledged
failures remain in history and can be retried individually. The failed section
also links to stopped preparation, imports, and trip or address work. See
[progress and recovery](background-tasks.md#investigator-progress-and-completed-imports).

**Processing → Run checks again** applies the same checks
to selected active evidence types. All active types start checked. Review the
counts, possible destinations and material before starting. An identical scope
with the same execution settings and case policy can have one active request.
Earlier results remain in
history. For a method that needs a selection or interpretation, open **Analyze
evidence** in Case overview or Processing. Choose **All analysis methods** in the
overview to filter by evidence type or search available names and descriptions. The chooser checks configured
routes without reading every source. Methods with a local variant remain
available when external services are off. Unavailable methods are grouped
by reason. Submission rechecks the selected sources and destination.

Before starting a method or running checks again on one record or selected
types, review the destinations and material on the form. If external services
become available or the displayed routes change, the selection stays on screen
for fresh review. A request that can run entirely locally can still proceed
when services are paused. Retrying a saved request returns its original runs.

The source picker shows 25 sources per page and keeps selections during
search and paging. Eligible methods include exact extractions and call
additions. **Extract document text** accepts original documents only.
To compare saved PDF extractions, choose **Compare PDF text**.
**Find evidence** checks eligible sources locally. When related search is
enabled, it also sends the submitted query to Cloudflare AI Search unless you
choose **Local only**. The
[email attachment comparison](analysis-extraction.md#find-a-file-in-email-attachments)
always searches locally. Check coverage and inspect the passage before
choosing a source. Only the matching transcript, extraction version or address estimate
carries its excerpt and inspection link. A match on the original itself may
also show other sources on that record under a separate heading. Related
sources receive the same eligibility checks as local choices. The picker follows
related results in order of relevance across evidence types when filling the 25
available choices. **Search all case material locally**
opens a separate tab for records outside the picker’s scope. Paging, clearing a
query and changing selections stay local. The same search choices apply when comparing plans with
locations or selecting observations and supporting records for sighting groups.

For a supplier’s ZIP, [Check a BagIt delivery](analysis-extraction.md#check-a-bagit-delivery)
always uses local search. Review the separate receipt for each acquisition in
**Processing**, including files that are missing, changed or outside the list.

Assign a writing sample or session boundary directly beside each source. A missing
page returns you to the first page. If a selected source becomes unavailable,
review the remaining choices and explicitly remove it before starting. Wait for
source changes to finish before starting analysis or opening claim review.
If an update fails, the draft stays in place and you can retry the picker
action. Blocked sources explain their prerequisites and stay visible until
resolved or removed. **Not yet inspected** leaves format support unknown.

Most methods allow up to 500 sources and 16 MiB of loaded material by default.
Check the [method guides](#supported-operation-guides) for tighter limits and
exceptions such as [recording transcription](analysis-extraction.md#resource-and-privacy-bounds).
Only the selected method's settings are saved. The person-specific
[writing workflow](analysis-communications.md#writing-samples-by-person) reads
a dated selection in batches.

Topic inference can retain independently calculated keywords as a partial result.
Topic and claim runs can retain verified suggestions and count rejected citations.
Session summaries disclose missing or unusable ranges. Source/access changes
or a changed execution route stop publication. A run queued for an unavailable
method version fails recoverably. Start a new run in Processing.

The evidence reader shows cited findings and links to **Analysis history**,
including superseded checks, reports, empty results and failures. Findings with
several citations appear once for each relevant evidence record.

## Inspecting run results

Saved results lead with findings, supporting entries, measurements, and cited
evidence. **Coverage and notes** shows gaps, warnings specific to the run, and
any open questions suggested by AI. Run overviews expand the notes when they
contain warnings about the run. **Finding details** holds technical anchors and
secondary measurements. **Analysis run details** or **Details and history**
holds selected inputs, execution settings, earlier runs, downloads and rerun
controls. Runs show 50 findings per page. Structured values paginate separately
at 200 values.

Model findings show **AI suggestion**. The catalogue marks **AI-assisted run**
when a run can combine suggestions and deterministic results. Citations show
reported participant names, original quotations, export rows, and the provenance
of transcripts, extractions, estimates and prior findings. **View cited evidence**
near the finding title jumps to these links. **View in conversation** opens the
cited text message in its direct conversation when available. **View trip** opens
a saved trip that currently contains the cited vehicle observation. Use **Back to
finding** from either view to return to that finding. Each citation keeps its
source link. Downloads retain saved wording and internal IDs.
Historical OCR keeps its [visible structure](analysis-extraction.md#visible-structure-in-images),
and plate findings keep source regions, private crops and score warnings.

Spatial findings link reported coordinates, selected address estimates and lookup
candidates to their sources. A saved run keeps the exact estimate it used and
warns if that estimate is no longer selected. Clearing an estimate prevents new
use. Coordinates and links remain available without tiles or JavaScript. See
[map privacy and fallback](maps.md#observation-maps-in-findings).

**Download results** saves private uncached JSON with results, inputs and
provenance. Archived, missing or changed exact inputs withhold dependent
results and downloads. Processing history retains the run and its status.
Progress updates in place, with a **Refresh status** fallback.

Workers check current verified edit access and exact source integrity before
work, transfer and publication. Cancellation prevents publication. Requests
already sent remain with their recipients. Duplicate delivery cannot reclaim
running or completed runs. **Run again** retains the original processing backend.
For **Extract document text**, a changed source snapshot blocks a rerun.
Choose the current documents in a new run to review them together.
Review the current destination and material before retrying. For an automatic
extraction, the notice also covers eligible text checks from the original batch
and any lookup of up to eight words in the case search index. If a destination
or the case setting changes, reopen the notice before sending anything externally.
Confirm an interrupted worker stopped before recovery. See
[worker recovery](background-tasks.md#failure-inspection-and-recovery).

## Supported operation guides

- [Extraction](analysis-extraction.md): formats, parser isolation, anchors, partial
  coverage and synthetic evaluation for documents/images/audio/OCR/transcription.
- [Email references](analysis-extraction.md#check-email-references) and
  [report exhibits](analysis-extraction.md#check-report-exhibits) compare
  selected originals locally and keep each earlier review.
- [Communications](analysis-communications.md): text spans, sample adequacy,
  native/inferred sessions, participant review, and CSV imports for iMessage and WhatsApp.
- [Locations](analysis-locations.md): gaps, grouping, dwell, proximity, co-location,
  geographic estimates and source limits.
- [Geographic context](analysis-geographic-context.md): feature candidates,
  historical snapshots, private downloads and configuration.

## External AI configuration

Pandect runs model-based checks through Cloudflare AI Gateway. Configure the
serving provider and gateway credentials on web and workers.

### Use external AI

After editing the local `.env`, run `make run` to apply settings to Compose web
and worker. For [native development](development.md#run-python-on-the-host),
restart both processes with `uv run --locked --env-file .env`. For a hosted
installation, apply the same settings to both services.

Configured models are available when
[external services](cases.md#external-ai-and-hosted-search) are on for the
case and the installation is online.

### Model choices for case owners

In [Case settings → Models by task](cases.md#external-ai-and-hosted-search), case owners can choose
OpenAI or Anthropic Claude models for each text task. With the gateway's OpenAI
key configured, **Image and scanned page text** and **Vehicle plate text** can
each use GPT-4.1 mini, GPT-5.4 mini, GPT-6 Luna, GPT-6.1 Terra, or GPT-6.2 Sol.
Both use the installation's vision default unless the owner chooses a model.
Recording transcription has its own model choices and defaults to Whisper
Large v3 Turbo.

Supported OpenAI Responses and Anthropic Messages models offer an **Effort**
setting for each text task through Cloudflare AI Gateway. The available
levels depend on the model. **Default** uses the task's configured effort or the
provider default. Higher effort can increase latency and token usage. New
requests use the saved effort and retain it with the execution settings.
See the [Claude effort guide][claude-effort] for how Claude applies effort.

The picker shows the resolved installation default. Previously saved models
outside the picker’s current list remain assigned while their routes are
configured.

[claude-effort]: https://platform.claude.com/docs/en/build-with-claude/effort

Pandect ships a release snapshot of the
[Cloudflare model catalog](https://developers.cloudflare.com/ai/models/).
Opening settings and searching its model list work offline. Available choices
depend on the task, supported request format and installation configuration.
Account entitlement, quota and provider availability are checked by the service
at request time.

For a release refresh, check out the intended revision of
[Cloudflare's documentation source](https://github.com/cloudflare/cloudflare-docs),
then run `python scripts/update-cloudflare-models.py /path/to/cloudflare-docs`
from Pandect. Review the generated catalog diff, including serving providers,
model IDs and request formats. The bundled catalog records its source revision.

| Environment variable | Additional model choices |
| --- | --- |
| `PANDECT_AI_TEXT_MODEL_CHOICES` | Comma-separated custom OpenAI IDs when the installation uses the OpenAI text route. Anthropic choices come from the bundled catalog. |
| `PANDECT_AI_TRANSCRIPTION_MODEL_CHOICES` | Comma-separated IDs for external recording transcription through Workers AI. |

Set the same configuration in web and worker. For custom model IDs, use models
qualified for the configured provider and request format. If a saved model is
retired, its task requires a new selection. Previously saved results retain
their original model and execution details.
Bundled Workers AI speech models use their supported audio adapter when selected
or configured as an installation default or choice. Custom compatible models
and the default Whisper Turbo route use the Workers AI JSON adapter.

### Using additional Cloudflare providers

Set the Cloudflare account, gateway ID and gateway token. For the account-level
AI REST API, supply a token with **Account → Workers AI → Read** in
`PANDECT_AI_WORKERS_TOKEN`. Choose how the installation authenticates to the
actual serving provider.

- For stored provider keys, configure the `default` alias on the gateway for
  each additional provider, then list its serving-provider ID in
  `PANDECT_AI_STORED_KEY_PROVIDERS` (for example, `anthropic`).
  The existing OpenAI provider-native connection supports a named key alias.
- To allow Cloudflare credits, explicitly set `PANDECT_AI_UNIFIED_BILLING=true`
  and configure the account's funding and limits in Cloudflare. This setting
  allows billed routes. It does not fund the account. Cloudflare's credential
  precedence applies when a default stored key exists. Key-only requests require
  stored credentials and cannot fall through to credits.

Pandect selects the configured gateway and serving provider on requests. The
model author can differ from the service receiving the request. The [case switch](cases.md#external-ai-and-hosted-search) controls these routes
together, including recording transfers. Review the recipients and material
beside the action. Consult the
[AI REST API](https://developers.cloudflare.com/ai-gateway/usage/rest-api/) and
[Cloudflare billing and credential rules](https://developers.cloudflare.com/ai-gateway/features/unified-billing/).

### OpenAI with a key stored in Cloudflare

Store an OpenAI provider key in your authenticated gateway's **Provider Keys**
section. You can reuse an existing key. Set these values in the ignored local
`.env` or in both hosted environments.

```dotenv
PANDECT_AI_ACCOUNT_ID=your_32_character_cloudflare_account_id
PANDECT_AI_GATEWAY_ID=your_gateway_id
PANDECT_AI_GATEWAY_TOKEN=your_gateway_authentication_token
PANDECT_AI_TEXT_PROVIDER=openai
PANDECT_AI_TEXT_MODEL=auto
PANDECT_AI_OPENAI_KEY_ALIAS=default
```

Use raw tokens without a `Bearer ` prefix. `PANDECT_AI_OPENAI_KEY_ALIAS` selects
the stored provider key; change it if your key has a custom alias. Pandect sends
`cf-aig-authorization` and `cf-aig-byok-alias`, and deliberately omits the provider
`Authorization` header so Cloudflare supplies its stored OpenAI key. No OpenAI API
key or Workers AI token is needed in Pandect for this text route. See
[Cloudflare BYOK](https://developers.cloudflare.com/ai-gateway/configuration/bring-your-own-keys/)
and [OpenAI integration](https://developers.cloudflare.com/ai-gateway/usage/providers/openai/).

With `PANDECT_AI_TEXT_MODEL=auto`, Pandect defaults to the OpenAI model for
each task below. Those models can be selected for other text methods when configured.
The **Case settings** page shows the resolved model, and the run retains it.

| Text analysis | Default OpenAI model | Reasoning effort |
| --- | --- | --- |
| Topic summaries and narrative relationships | `gpt-6-luna` | Medium |
| Claims and commitments | `gpt-6-luna` | High |
| Message-session summaries | `gpt-6.1-terra` | Medium |
| Semantic conversation links | `gpt-6.1-terra` | High |
| Evidence chat and retained question-driven synthesis | `gpt-6.2-sol` | High |
| Claim comparison and automatic message leads | `gpt-6.2-sol` | Medium |

An explicit model ID sets one default for all OpenAI text tasks. To use
task-based defaults, set the value to `auto` for both web and worker.

OpenAI uses the Gateway's `/openai/responses` endpoint for these tasks.
The installation route allows up to 32,768 completion tokens, including
reasoning, and a 300-second client timeout with a matching Cloudflare
request-timeout header. [Evidence chat](cloudflare-agent.md#configure-the-private-route)
limits each attempt to 4,096 output tokens and shares 150 seconds of model time
across all requests and retries within a callback. Reasoning tokens
are billed as output. See [OpenAI reasoning budgets](https://developers.openai.com/api/docs/guides/reasoning)
and [Cloudflare request timeouts](https://developers.cloudflare.com/ai-gateway/configuration/request-handling/).
Requests use `store=false` and JSON-object output. Pandect applies source-quotation
and domain validation before accepting suggestions. Refused, incomplete,
malformed, or unsupported replies cannot supply suggestions. Some methods can
still publish independently calculated results, such as topic keywords, with
[partial coverage](#retained-processing).
An explicitly pinned GPT model must support these Responses API parameters.
Model availability/access and analysis
quality require live qualification. See [OpenAI JSON output](https://developers.openai.com/api/docs/guides/structured-outputs).

### Cloudflare configuration

| Environment variable | Purpose/default |
| --- | --- |
| `PANDECT_AI_ACCOUNT_ID` | Cloudflare account ID. |
| `PANDECT_AI_GATEWAY_ID` | Operator gateway ID. |
| `PANDECT_AI_GATEWAY_TOKEN` | Gateway authentication, sent as `cf-aig-authorization`. |
| `PANDECT_AI_TEXT_PROVIDER` | `workers-ai` selects Cloudflare Workers AI. `openai` selects OpenAI through Cloudflare. Workers AI is the default. |
| `PANDECT_AI_TEXT_MODEL` | Defaults to `auto`. OpenAI uses the task table above. Workers AI uses `@cf/meta/llama-3.3-70b-instruct-fp8-fast`. An explicit model ID sets a single default for the selected text provider. |
| `PANDECT_AI_OPENAI_KEY_ALIAS` | Stored OpenAI provider key alias; `default`. |
| `PANDECT_AI_WORKERS_TOKEN` | Account token for Workers AI and catalog routes using Cloudflare's account-level AI REST API. |
| `PANDECT_AI_VISION_MODEL` | OpenAI Responses-compatible vision model for OCR and plate recognition. Defaults to `gpt-4.1-mini`. Configure the gateway OpenAI key and select OpenAI as the text provider or include `openai` in stored key providers. |
| `PANDECT_AI_TRANSCRIPTION_MODEL` | Installation default for external transcription on Workers AI, initially `@cf/openai/whisper-large-v3-turbo`. |

Workers AI uses `gateway.ai.cloudflare.com/v1/ACCOUNT/GATEWAY/workers-ai/MODEL`
and sends its separate upstream token in `Authorization`. Text inference uses a
4,096-token output allowance and temperature zero. On this route the default
Llama 3.3 70B model uses a structured response schema for
[Evidence Chat](cloudflare-agent.md#investigation-and-recovery). The native
text endpoint can wrap a complete JSON response in a plain or `json`
Markdown code fence.
Pandect rejects surrounding prose and still checks the result. The optional
[search comparison](cloudflare-search.md#passage-ranking) uses a separate
128-token request through the account-level API. Vision uses a gateway-stored
OpenAI key and a Responses-compatible vision model. Screenshot message
extraction defaults to GPT-6 Luna. The case owner can select its model under
**Case settings → Models by task**.
For Workers AI recording transcription, set the Cloudflare account, gateway and
gateway token plus `PANDECT_AI_WORKERS_TOKEN` in web and worker. Use a Cloudflare
API token with the account's Workers AI Read permission. Pandect checks the
transcription configuration before queueing a new attempt and again before
sending audio. Once the configuration is available, reopen the failed run and
start a new attempt.
Other speech routes accept the prepared WAV chunks in the format supported by
their endpoint. Pandect keeps supplied segment timestamps. For word-timed
replies, it groups speech into readable phrases at sentence endings, pauses
and short intervals, using the original word times as anchors. Text-only
replies retain the original chunk boundaries and show partial coverage. See
[Gateway authentication](https://developers.cloudflare.com/ai-gateway/configuration/authentication/)
and [Workers AI integration](https://developers.cloudflare.com/ai-gateway/usage/providers/workersai/).

### Limits, retention, and recovery

Default Workers AI JSON and installation-selected OpenAI vision requests time
out after 60 seconds. Catalog routes and installation-selected OpenAI text
requests use 300 seconds. Model inference routes allow 8 MiB requests
and 2 MiB responses. Each HTTP attempt records its case, model, bytes, and run or
Evidence chat turn. Missing token usage stays unknown. Provider limits apply.
AI Gateway requests and Cloudflare investigation Agent deliveries share daily
admission limits across web and workers. The installation allows 5,000 attempts
and 1 GiB of encoded request bytes per UTC day, including retries. Recording
transcription uses the installation allowance and records each attempt against
its case and run. Other inference also has daily limits of 256 attempts and
64 MiB per account, and 512 attempts and 128 MiB per case. Provider token and
billing limits also apply.

Match web and worker configuration. Pandect retains the provider, API format,
stored-key alias, and inference settings without secrets. Changing the route or
turning external services off stops queued work for the previous settings.
Start a new request to use the current route. Retained results stay readable.

Review logging and retention with the provider and, if used, Cloudflare.
`store=false` for OpenAI and the Cloudflare skip-cache/no-log headers are subject
to each service's retention policies. Payloads, secrets and provider exception
bodies stay out of routine telemetry. Authentication, quota, throttling, timeout,
invalid output and missing configuration fail recoverably. Throttling and
transient HTTP 502/503/504 errors, including Anthropic HTTP 529, get one retry
with renewed access and destination checks. Exhausted quota stops the attempt.
Routine tests mock inference. Reports and deterministic checks need no AI
credentials.

## Data and code boundaries

[Architecture](architecture.md#dependency-boundaries) owns app and parser
boundaries. In `core.analysis`, `services` manages runs, `source_selection` pins
exact versions, and `source_resolution` checks current integrity and
dependencies. `result_reader` selects and ranks the saved findings before
building citations. `measurement_values` resolves record names for the
visible pages of retained fields. The worker uses the `operations` registry
and `result_validation` before publishing saved results and the relational
findings catalogue together. Migrations can backfill projections from saved JSON without
reading originals or rerunning analysis. Startup never rebuilds projections.

## Deleting an imported source

Superusers with current case access confirm deletion through **More → Delete
evidence** or scoped admin. [Evidence deletion](evidence.md#permanent-deletion)
owns inventories, stale confirmation, dependency cascades, publication locking
and post-commit cleanup. Whole-case deletion removes analysis/context; unrelated
originals, people and vehicles remain outside source deletion.
