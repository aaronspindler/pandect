# Private case search

Open a case and choose **Search this case**. Submitting a query searches the
saved text in PostgreSQL. With the case owner's permission and a configured
private index, it also asks Cloudflare AI Search for related passages. Search,
Evidence Chat and source selection always use the open case. A membership in
another case grants no additional scope here.

## Read the results

- **Exact matches** counts matching records and occurrences separately. The
  default is a case-insensitive literal substring. `van` matches `minivan`.
  **Whole words** checks the boundaries of the match. **Match case** preserves
  capitalization. Punctuation, accents and spaces before, within or after text
  matter. Percent, underscore and backslash are ordinary characters.
- **Related results** ranks passages by meaning. For example, `airport pickup`
  can lead to a message that says “Meet me at arrivals.” Ranking can miss a
  relevant source. A score or the size of this list cannot establish a count.
  Expand **Conversation** to read the messages in that result. Each has its
  own link, reported sender and time. Opening the disclosure stays local.
  A single message links directly to its original. If the operator enables
  [passage ranking](#passage-ranking), Cloudflare Workers AI may compare
  the query with excerpts from any eligible source in the case.
- **Local only** keeps the query in Pandect. Typing, browsing lists, applying
  collection filters and paging through exact matches remain local. A list
  filtered for `airport` excludes a message that only says “Meet me at arrivals.”
  A search term can still appear in browser history, reverse proxy URLs and
  the optional [request audit](request-activity.md). Keep query strings out of
  access logs and review audit retention before use.

**Filter results** reveals the record type and dates. **Apply filters** also
applies the exact matching options beside it. **Clear filters** keeps the
query and runs a local search. **Clear search** drops the query. To repeat a
related search after returning from an original, submit the query again.

With JavaScript the two result groups can load independently. The full-page
form works without it. Each related search has one 15-second budget for the
privacy checks, retrieval and verification. Evidence Chat shares that budget
between the source and interpretation rankings. Local search stays available
during an outage, an unfinished upload, or when the case switch or an
[air gap](operations.md#air-gap-mode) blocks external services.
A partial scan shows the hits counted so far. Continue it to finish. Missing
extractions, partial-only text, failed processing and unavailable sources
limit what a zero result can establish. An eligible complete extraction
covers a file even if an earlier attempt was partial. Check **Processing** for
work that still needs attention.

Open a result to inspect its original message, document passage, recording
time or record section. Repeated words in a message count separately. The
two starts of `ana` in `banana` count as two occurrences in one record.
A match stays within one field or message. Structured finding values and
imported location columns match their original text, including quotation
marks. Formatting, field names and separators do not add occurrences.
Independent records with identical wording each count. A source picker in
a report or finding lets the investigator inspect and choose an eligible
original. The server checks the selection again when saving.

Counts in **Related results** cover verified passages for this query.
The coverage notice below them describes the whole case, even when a filter
narrows the query. **Check indexing status** opens Processing. If Pandect
cannot check storage for an original, verification stops. The page keeps any
passages verified so far and reports incomplete coverage. A confirmed missing
original excludes that passage but allows the remaining checks to continue.

Collection filters limit how much text they scan and how long they spend
on a request. If the scan cannot finish, the notice explains that the
list omits the text filter. Use **Search this case** to check all eligible
text in batches.

## Material, provenance and counts

Eligible text includes active evidence, supplied transcripts, retained
extractions, source descriptions, case details, people, vehicles, places,
reported accounts, saved trips, dated [Important notes](cases.md#important-items),
legacy record notes, review reasons, findings, reports and saved AI suggestions.
A suggestion can have no supporting original. Results preserve its origin and
review state. **Unreviewed AI hypothesis** identifies an unreviewed suggestion.
A generated chat answer is never another independent source.

The [Evidence Chat Agent](cloudflare-agent.md) uses the same case boundary.
For a count question Pandect shows the inferred terms and scope. Inspect or
change those terms and open the matching sources. Message counts use the
original message bodies, so a repeated quotation in a finding or report does
not increase the number of messages. Evidence Chat retrieves source material
and interpretations separately, checks citations locally and shows coverage
limits. Hosted chat needs the configured external services.

The local reader uses the saved fields directly. PostgreSQL trigram indexes
narrow candidates on large text fields. The same literal matcher verifies
candidates and maps Unicode case-folded matches back to original character
positions. Short terms and punctuation can need more work. Broad searches
run in bounded batches. Signed continuations carry a source position, counts
and references for the current page. They expire after an hour. The server
checks the case, investigator, criteria and collection revisions again on
resumption. Refresh when the records or your access change.

Dates prefer the source event time when available. A date-only message keeps
its original calendar date. Its search date falls back to collection or
creation time. Chat filters that require an occurrence time exclude undated
events. A possible trip uses its saved interval.

## Configure the private index

Direct uploads start disabled, including upgrades with an existing token.
Local search works without Cloudflare credentials. Before enabling the route,
qualify it with generated material in a separate installation and namespace.
Enabling the installation route makes **all** eligible cases with external
services already enabled candidates for automatic indexing.

1. Create a dedicated AI Search namespace. Disable its
   [public endpoint](https://developers.cloudflare.com/ai-search/configuration/retrieval/public-endpoint/namespace/)
   and public access to its instances. OpenPandect uses `openpandect`. Use
   separate credentials and a different namespace for qualification.
2. Set the same account, namespace, token and activation flag on web and every
   worker. Keep credentials server-side. Review the
   [deployment example](../.env.dokploy.example) and
   [upgrade order](operations.md#upgrades-and-hosted-deployment).
3. Check provider retention, usage, exported logs and application audit
   settings. Requests disable AI Gateway logging and caching. Review
   [Logpush](https://developers.cloudflare.com/ai-gateway/observability/logging/logpush/)
   separately. Do not export bodies, evidence, prompts or credentials.
4. After qualification and deployment approval, start on an installation
   whose enabled cases are all in the approved pilot. Verify the case owner
   sees the destination and scope under
   [External services](cases.md#external-ai-and-hosted-search).

| Setting | Value |
| --- | --- |
| `PANDECT_CLOUDFLARE_ACCOUNT_ID` | Cloudflare account ID. Falls back to `PANDECT_AI_ACCOUNT_ID`. |
| `PANDECT_CLOUDFLARE_SEARCH_NAMESPACE` | Private namespace. Defaults to `production`. |
| `PANDECT_CLOUDFLARE_SEARCH_TOKEN` | Account token with AI Search Edit and Run permissions. |
| `PANDECT_CLOUDFLARE_SEARCH_DIRECT_ENABLED` | Set to `true` to allow the qualified direct route. Defaults to `false`. |
| `PANDECT_CLOUDFLARE_SEARCH_PASSAGE_RANKING` | Set to `true` to allow [passage ranking](#passage-ranking) on the same account. Defaults to `false`. |

Pandect provisions one private instance per enabled case with eligible text.
It sends UTF-8 passages through the [Items API](https://developers.cloudflare.com/ai-search/api/items/rest-api/).
[Built-in storage](https://developers.cloudflare.com/ai-search/configuration/data-source/built-in-storage/)
uses Cloudflare-managed R2 internally. Pandect does not stage search objects
in a bucket. [Original media](operations.md#private-cloudflare-r2-media-storage)
stays in its existing store. Uploads contain derived text and filter metadata.
The provider also receives the submitted query for a related search. A separate
analysis task can have its own approved inputs.

## Passage format and retrieval

A regular passage holds up to 2,048 characters. A conversation passage can
group up to 16 consecutive messages and 12,000 characters. Grouping respects
the case, participants, source export and thread. It breaks at long gaps.
Manual messages use half-hour windows with smaller windows in busy periods.
Ambiguous order and long messages can require separate passages. Pandect
maps dialogue ranges back to individual senders, times, revisions and source
links. Repeated matching lines can lead to several original messages.

Case search shows up to 30 verified passages. Each matching chunk
occupies one rank. Expand a conversation to read the eligible messages in
source order. Pandect skips duplicate offsets in overlapping chunks and
excludes generated speaker headings from quotations. By default the preview
favours body text, a literal match and then a longer message. The optional
comparison can choose a specific supporting message. Metadata previews
carry a label.

For longer material, Pandect can move the excerpt to a matching phrase or
a nearby group of query terms. A verified quotation from the comparison
usually takes precedence. If the model would replace a body excerpt with
metadata, Pandect discards the entire suggestion and keeps the ordinary
results. In a passage containing both, a complete query in metadata can
bring that value into view. A partial match in a title or other metadata
leaves the preview on the body. Its place in a tie still depends on where
the query matched. Passages containing only metadata remain
eligible. When a match falls inside one complete field that fits
the 240-character citation, Pandect keeps the whole value in view.
Offsets refer to the original text, including when an
uppercase search term represents a different number of Unicode characters.
The preview stays on one side of the boundary between body and metadata.
A picker can show a finding alongside the original it cites. Separate
transcript and extraction choices keep their own version-specific matches.

Evidence Chat has six related citation slots. Source selection considers up
to 50 citations before applying eligibility and page limits. A verified reply
and its supporting line can take the first two slots. When the comparison
selects just one ordinary message, Pandect considers its immediate neighbours
for context, starting with the preceding line. When two replies from
different passages are selected, both take priority, followed by their
individual context. Each remaining passage gets a chance to
supply a preview before Pandect adds more messages. If cited context
leaves too few slots for these previews, direct literal hits take priority.
Other previews keep their passage order. If every slot fills
with a preview, Pandect can keep a two-message exchange at the top
together. It preserves selected sources and a literal match in the last slot.
For the picker, adding this extra reply requires the last citation to
contribute exactly one original that no earlier citation represents.
An original and its extraction can occupy two citation slots while
adding only one choice. Reports that supply no choice do not count as
earlier matches. Chat uses the individual source versions.
Additional chunks from the same exchange follow the first chunks of other
exchanges within a ranking. A multiword query favours nearby dialogue,
regardless of the final question mark. A direct metadata match remains
eligible. Neighbouring context comes from the message bodies. When only
some replies fit, Pandect favours exchanges whose preview contains a
query term. Equally supported replies keep their passage order. Message
length helps choose between lines within one passage.

Opaque filenames identify individual revisions. Pandect keeps local hashes,
source identities and anchors. Five [metadata fields](https://developers.cloudflare.com/ai-search/configuration/indexing/metadata/)
support filtering. `pub` is the availability time, `from_at` and `to_at` are
the time interval, `kind` is the record type and `surface` identifies the
source category. Authorization and review decisions stay in Django.

New instances use Qwen3 Embedding 0.6B,
[256-token chunks with 10% overlap](https://developers.cloudflare.com/ai-search/configuration/indexing/chunking/)
and a default similarity threshold of 0.4. The keyword index, OCR, file
summaries, query rewriting, reranking and similarity caching default to off.

### Passage ranking

Ordinary related results require a vector score of at least 0.4. Each lookup
requests up to twice its result limit, capped at
[50 candidates](https://developers.cloudflare.com/ai-search/configuration/retrieval/result-controls/).
Evidence Chat interleaves separate rankings of source material and
interpretations. The same thresholds apply across formats. A score measures
similarity and cannot establish that a detail is true.

The optional comparison requires `PANDECT_CLOUDFLARE_SEARCH_PASSAGE_RANKING=true`
and the search account's `PANDECT_AI_GATEWAY_ID`, `PANDECT_AI_GATEWAY_TOKEN`
and `PANDECT_AI_WORKERS_TOKEN`. Review retention, log exports, costs and the
expanded transfer before opting in. The earlier message-only setting does
not authorize this transfer. Enabling or disabling the comparison does not
change stored passages or require another upload.

The check applies to queries with at least two distinct words and a
candidate allowance of at least ten. Digits, double quotes and an @ sign
keep the ordinary threshold. Eligible lookups consider candidates scoring
as low as 0.33. Pandect verifies the case, source version, hash and returned
text locally. It skips comparison on verification gaps and when there is
only one short ordinary excerpt.

At most ten verified passages enter one Workers AI request. Stronger matches
come first. Pandect sends the query and up to 16 numbered values per passage
to `@cf/meta/llama-3.3-70b-instruct-fp8-fast` through Cloudflare AI Gateway.
The values can contain names, dates, source descriptions, transcripts, notes,
review reasons or unreviewed suggestions. For messages the comparison uses
only the body. It omits synthetic headings and uses temporary numbers.
Long values can be shortened around the query. The encoded query and
excerpts must fit in 16 KiB. The comparison allows up to 128 output tokens,
one attempt and the same 15-second lookup deadline, leaving the final
second for local checks. Comparisons share the [daily inference
allowances](analysis.md#limits-retention-and-recovery) with Chat and other
model tasks. A rejected reservation skips the comparison and keeps ordinary
verified results. It leaves local exact matching available.

The model can identify up to two supporting entries. Pandect requires an
offered number and a unique, verbatim substring of the corresponding value.
Pandect omits identical values within a passage because the quotation
could identify several lines. A comparison can promote two independent
sources for a multi-part question. The selected passages retain their
relative vector order even if the model lists their numbers in reverse.
Within one exchange the model can choose a reply for the preview and
identify its supporting message. Both retain separate citations.
The remaining ordinary passages keep their relative order.

If ordinary passages fill the result limit, no weaker passages go to
Workers AI. Overlapping chunks that focus on the same source, version
and character offset count once. The next distinct verified excerpt
within the same candidate page can fill that slot.

At most one passage below 0.4 can fill a spare rank. Its support must
come from that passage alone. The comparison has to quote two distinct
entries or a self-contained statement. Pandect rejects a single quotation
with fewer than two distinct words, whether it appears alone or in a group.
Only quoted entries can enter the individual citation budget. For a single
weaker quotation, Pandect limits other passages to previews and direct
phrase matches. Case search keeps the whole verified group expandable.
An ordinary reply has priority over a weaker context line when space runs
short.

Abstention, an invalid quotation or an unavailable comparison leaves the
ordinary ranking available. Check the source and its origin before relying
on it. Even an exact quotation can concern the wrong event.

### Source verification

Every admitted key must resolve in the active instance. Pandect checks the
current material and digest and shows the locally verified excerpt.
Cloudflare can still return a passage in search after its item lookup
shows it has been withdrawn. Pandect withholds superseded, archived or
unverifiable matches.

## Indexing and recovery

The worker records changes durably and discovers existing cases in pages of
50 on startup. It discovers up to 500 source IDs at a time, prepares up to
16 windows per step and transfers up to four passages concurrently. Each
upload uses the same key across retries. After a lost acknowledgement or
conflict, the worker checks the exact remote identity and file contents
before accepting the upload. Unresolved collisions require review.

**Processing → Cloudflare AI Search indexing** distinguishes eligible
sources, usable passages, pending changes, failed work and removals.
Accepting an upload, polling an unchanged item or finishing a delivery
does not advance the last confirmed progress time. Polling checks the
most recently changed files first. If the page omits older uploads,
Pandect narrows the lookup by publication time and
checks the full item IDs and keys. Signed keys exceed Cloudflare's 64-byte
string filter limit. An omitted item still needs an individual status check.

Investigate pending uploads without progress for an hour. Available
related results remain usable while other items are pending.

### Source coverage

Processing counts each eligible source once, regardless of its passage
count. In a conversation, each message shares the status of its group.
A source with an indexed passage can still have unfinished, failed or
rechecking passages. Check the fully indexed total separately. Other
sources may be pending their first passage, omitted with no passage pending,
or unavailable since indexing. Counts are local and grouped by source type.
A file can supply metadata alone. A finished index cannot establish that
every file has searchable content or remains available.

Changes to case material also queue checks of notes on saved replies.
When preparation finds that a reply lost its verified sources, it removes
the reply's notes from the index and coverage totals.

Coverage totals exclude results linked directly to an archived original
through the run or a saved finding. Archiving an export excludes the
messages, calls and vehicle locations it supplied, along with their call
attachments, trips and analysis results that use those records directly.
A message from overlapping screenshots counts once while at least one
verified screenshot remains active. If evidence confirmed its sent time,
that evidence and any export that supplied it must also be active. An
estimated time needs no separate source. The same checks apply to analysis
results that use the message, even when a report displays only a sample
of its sources. Imported records keep their own archive status in Evidence.

A result can still count in this inventory when only an earlier result
depends on archived evidence. Before returning a report, finding or extracted
passage, Pandect checks those indirect links at the search cutoff. The worker
checks them against current evidence before upload. Each check follows up to
eight levels and 500 distinct earlier results, excluding the selected result.
Earlier results already loaded count toward those limits. A separate 16 MiB
limit applies to the combined input lists and parameters the check fetches
for additional earlier results.

If the chain is invalid, exceeds any limit or cannot be verified, Pandect
withholds the passage from search and blocks the upload. An incomplete
check cannot confirm that Cloudflare removed an existing copy.

If the inventory takes longer than one second to check, the page reports the
incomplete check and keeps verified results. Reload Processing to try again.

An archived source triggers withdrawal of dependent passages even if storage
for another input is unavailable. If Pandect cannot check storage for an
otherwise eligible passage, the worker keeps its receipt and retries after
15, 60 and 240 seconds.
Processing shows incomplete coverage if those retries fail. Restore access to
the files and select **Resume indexing**. A confirmed missing original still
retires the affected passage.

The worker remembers when a previously indexed source could no longer be
verified, even after the last passage is removed. Restore access to the
originals and use **Recheck and resync index** to prepare fresh passages.
Older removals without that history appear as omissions. New checks clear
the unavailable status when the worker can verify the source again.

### Recovery controls

Owners and editors can use these controls in Processing.

- **Nudge indexing** checks a queued delivery. It leaves scheduled retries and
  active claims alone. Worker startup also checks for lost successors after
  a five-minute grace period.
- **Resume indexing** retries interrupted work after the underlying issue is
  resolved. Transient failures use bounded delays of 15, 60 and 240 seconds.
  Provider throttling respects the shared cooldown and `Retry-After`. Local
  rate deferrals preserve retry attempts. An exhausted plan requires capacity
  review. Polling an upload has a one-day limit.
- **Recheck and resync index** compares current source revisions with
  [paged remote inventory](https://developers.cloudflare.com/api/ai-search/items/methods/list/).
  It checks individual keys, IDs, filter metadata, byte counts and indexing
  state. Uploads and withdrawals can shift pages and require a new pass.
  A missing receipt requires an instance-specific signature before orphan
  removal. Unmanaged files and unconfirmed removals block verification.
  A routine inventory comparison cannot detect every same-length remote edit.
  Retrieval still verifies the returned excerpt against the local revision.

Archiving or restoring evidence queues checks of dependent passages in the
same transaction. The worker saves affected result IDs and checks their
derivatives in pages before unrelated uploads. This includes reports that
cite an imported record only in an older finding and later results that
copied those reports. An archive can also restart a failed active index.
The query that saves affected result IDs skips PostgreSQL just-in-time
compilation. It has a ten-second limit, preserves any shorter database
timeout and restores the prior compilation setting.

If an earlier worker processed archives of exports, individual imported
records or screenshot sources, finish or recover any existing recheck,
then run **Recheck and resync index** on the current direct index. Verify
that no removals remain pending. Upgrading alone cannot confirm removal of
an old copy. Review legacy destinations separately.

Renaming a person or vehicle refreshes records that display the label.
Saving unchanged details preserves existing passages. Publishing or
invalidating trips refreshes the affected vehicles' trip passages.
Local address-lookup progress leaves the index unchanged.

During a full recheck, the worker can remove up to four obsolete passages
concurrently under the shared account limit. A timed-out deletion can still
be pending at Cloudflare. The worker checks the item by ID and clears the
receipt when removal is confirmed. If retries run out, check Processing and
use **Resume indexing** to retry pending cleanup and failed passages.

Receipt signatures use Django's signing secret. Stored signatures keep local
receipts usable after key rotation. Older signed files missing a local
receipt need a matching signing key or Django signing fallback. Without
one, review those files separately.

### Shared request limits

Interactive related search allows up to 16 lookups per account, 24 per
case and 36 per installation each minute. Processing and its live updates
share a separate budget with the same limits for local coverage checks.
If the budget runs out, reload Processing after a minute. Indexing status
and history remain visible. If the configured destination differs from
the saved index or is missing, check the configuration before retrying.

The account budget is shared across workers. Pandect paces API calls at
3.5 per second with a burst of 24 and reserves capacity for interactive work
and deletion. When a background batch runs out of capacity, the next one waits
for existing reservations to drain. This keeps normal queueing out of provider
errors and leaves the retry allowance intact. Other clients also consume the
[Cloudflare allowance](https://developers.cloudflare.com/fundamentals/api/reference/limits/).
Track usage by case and operation. `search_accounting_deferred` means Pandect
queued an accounting retry with receipt IDs and byte counts. That retry sends
no provider request.

### Operator commands

Inspect the current delivery first. Run commands in the application environment.

```sh
python manage.py prepare_case_search --case CASE_UUID --status
```

Read the status label first. A ready index can also have a delivery token.
**Private instance cleanup** refers to a retired index. Check the
[case and installation settings](cases.md#external-ai-and-hosted-search)
and [direct route](#configure-the-private-index) before recovery.

Run only the command appropriate to the current state. Both can change
the private index. For a full reconciliation, use `--retry` after the
current delivery settles. Pandect checks or recreates the instance,
reconciles outdated receipts and restores missing items. For an interrupted
delivery, verify that the matching worker stopped before passing its token
to `--confirm-interrupted`. A superseded delivery cannot publish against a
later case revision.

```sh
python manage.py prepare_case_search --case CASE_UUID --retry
python manage.py prepare_case_search --case CASE_UUID --confirm-interrupted DELIVERY_TOKEN
```

`python manage.py prepare_case_search --initialize` queues discovery and the
interrupted-delivery check when the route is enabled. Workers that consume the default queue
schedule the same work on startup. It does not authorize deletion or a rebuild of an index
the owner explicitly removed.

## Retention and deletion

Turning off external services stops new transfers and retains the private
search copy. An air gap also blocks cleanup. Existing provider work cannot
be recalled. Re-enabling the same destination reconciles current text against
the retained instance. Local changes stay searchable throughout.

An owner can choose **Delete search index** and confirm the displayed
destination separately. This immediately prevents further use of that
instance. Cleanup remains pending while transfers are blocked. The next
deliberate change from off to on requests one fresh index. Late deliveries
for the old instance cannot act on its replacement.

Whole-case deletion can leave an opaque cleanup target. After confirming
the intended case and original account, an operator can resume an already
authorized, pending direct-instance deletion.

```sh
python manage.py prepare_case_search --cleanup --case CASE_UUID
```

Omitting `--case` here covers every eligible pending deletion in the
configured account. The command skips existing cases with external
services off or case deletion pending. Deletion is complete only after
Cloudflare confirms absence. The command leaves older staged search copies
and superseded destinations intact for separate operator review.

## Upgrade, qualification and rollback

Back up PostgreSQL and matching media, rehearse restoration in isolation and
drain the old workers. Leave the direct route disabled. Follow the
[hosted migration order](operations.md#hosted-migrations) or the self-hosted
upgrade procedure. The migrations add case revision tracking and delivery
state, build concurrent trigram indexes and restore search projections for
previously hidden report suggestions. Allow time and disk space for index
builds. [Both migration histories](operations.md#upgrades-and-hosted-deployment)
converge at `core.0070_merge_search`. Restore search receipts and delivery
records with the PostgreSQL backup. Verify the case settings before
resuming workers. Check historical citations, originals, permission boundaries and
local counts before enabling external work.

Check the [qualification exercises](validation.md#case-search-qualification)
and [provider limits and pricing](https://developers.cloudflare.com/ai-search/platform/limits-pricing/).
Estimate files using actual groups and windows, including temporarily retained
revisions and instance slots. Free instances allow 100,000 files. A paid
vector instance can hold one million, but one complete inventory pass can
enumerate only 10,000 pages of 50. Keep the pilot within the smaller applicable
limit. Beyond 500,000 files Pandect cannot certify a full inventory and
shows how many current passages exceed that limit in Processing, related
results and the case status command. This estimate grows during preparation
and excludes pending removals. Allow extra room for those copies and check
the actual plan, storage, overlap, ingestion tokens and query charges before
expanding the pilot.

To stop the rollout, disable the direct route on every application process,
drain in-flight workers and keep local search available. Preserve receipts,
indexes and work records for reconciliation. Restore a compatible database
and matching media from the rehearsed backup if necessary. Never restart
superseded staging jobs. Close the rollback window and obtain separate
authorization before removing any old search copies. Keep original evidence
and its storage credentials intact.
