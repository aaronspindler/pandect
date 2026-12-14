# Private case search

Case Search, record filters and Evidence chat retrieve passages from a private
Cloudflare AI Search instance per enabled case. **Search evidence across cases**
on the case list queries up to eight accessible enabled cases per page and shows
up to four verified ranked passages per case. Open a case's search for up to
30 passages and record type and date filters. Each across-case page shares an
eight-second lookup budget, including provider connection and response time.
Cases skipped when the budget runs out keep their direct search links. Counts
reflect the ranked passages returned. **Browse case evidence** opens the
retained collection. When external services are off or the installation lacks
a search destination, case-wide keyword controls are hidden. **Search evidence
across cases** appears when at least one accessible case is enabled and the
installation can use the configured destination. People and
Vehicles use local case fields when hosted search is disabled or unavailable.
Other collections retain structural filters and show a notice if a keyword
query cannot run. A temporary outage or an index still preparing its first
passages leaves those collections browsable.

Quick matches show up to six passages. Opening all results from a filtered
search carries the selected record type and dates forward. **Search evidence
content** and the packet picker use up to 50 ranked passages from active
records. Multiple passages can point to one record. Archived-only Evidence
browsing skips the hosted query. Clear keywords to keep browsing with the
remaining filters, including archived records.

For retained text, a passage link highlights the verified portion of the
original. When a search chunk also contains metadata, a phrase in the original
can still be highlighted. A metadata-only match opens the record. A direct
message match opens its conversation at the message. **Back to case search**
restores the query and filters from both kinds of reader.

**Case search** shows verified passages first. Opening the form or applying
filters without a search term skips the coverage check. If coverage is limited,
**Check indexing status** opens the search section of Processing. The notice
describes sources across the case, even when the query has type or date filters.
Passage counts on the results page include only verified matches. If Pandect
cannot check storage for an original, Case search stops checking further
matches. The page keeps any passages verified so far and reports incomplete
coverage even when no passage could be verified. If storage confirms an
original is missing, Case search skips that passage and continues checking
other matches. The warning appears before the next indexing pass.

## Configure the production namespace

1. Use the private `openpandect` AI Search namespace for OpenPandect. For other
   installations, create a private namespace for the deployment. Give tests
   separate credentials and a namespace with its public endpoint disabled.
2. On web and worker, set `PANDECT_CLOUDFLARE_SEARCH_TOKEN` to an account token
   with AI Search Edit and Run permissions. Set the same
   `PANDECT_CLOUDFLARE_SEARCH_NAMESPACE` on both services. The
   [OpenPandect Dokploy example](../.env.dokploy.example) sets it to `openpandect`.
   For the shared Dokploy setup, reference the same project variable on
   both services. Set `PANDECT_CLOUDFLARE_ACCOUNT_ID` if it differs
   from `PANDECT_AI_ACCOUNT_ID`.
3. Review retention and logging. Pandect checks namespace and instance privacy
   and the current external services policy before uploads and queries. Requests set Gateway
   headers to skip logging and caching. Service retention terms still apply.
4. Creating a case or enabling [external services](cases.md#external-ai-and-hosted-search)
   queues its private index when search is configured. If search was added
   later, the first query can start preparation. To prepare an existing
   enabled case in advance, run `python manage.py prepare_case_search --case CASE_UUID`
   in the application environment. Preparation checks the case owner's access
   and verified email. It can also recheck a ready index. An unrelated model
   change keeps the index. Changing the search destination or re-enabling
   the case creates a replacement.

See the [instance API](https://developers.cloudflare.com/ai-search/api/instances/rest-api/),
[Items API](https://developers.cloudflare.com/ai-search/api/items/rest-api/),
[search API](https://developers.cloudflare.com/ai-search/api/search/rest-api/)
and [namespace endpoint settings](https://developers.cloudflare.com/ai-search/configuration/retrieval/public-endpoint/namespace/).

### Use R2 for bulk indexing

AI Search uses the installation's [shared private R2 bucket and S3
credentials](operations.md#private-cloudflare-r2-media-storage). Use the
existing `openpandect` bucket for OpenPandect. The shared R2 account must
match the configured AI Search account. Keep `r2.dev` and custom bucket
endpoints disabled.

After applying the migration, set `PANDECT_CLOUDFLARE_SEARCH_R2_TOKEN_ID` on
web and worker to the ID of a registered [AI Search service
token](https://developers.cloudflare.com/ai-search/configuration/indexing/service-api-token/)
with access to the shared bucket. Cloudflare uses this token to read the R2
source. Leave its ID blank to create built-in upload indexes. Give the AI
Search API token **Workers R2 Storage Metadata Read** so Pandect can check
bucket privacy.

Pandect stores derived search passages under `ai-search/<opaque-instance-id>/`,
separate from the original media keys. Each private case index must report
exactly one R2 path filter in `source_params.include_items`, with the value
`ai-search/<opaque-instance-id>/**`. A source prefix alone allowed sibling
objects into the AI Search inventory during live testing. Pandect rejects
missing, expanded, or conflicting filters before staging, syncing, or
querying. Case membership and the current external services setting continue
to govern what Pandect sends and returns. AI Search keeps its own indexed
copy of passage content, so apply retention requirements to both services.
See [Cloudflare path filtering](https://developers.cloudflare.com/ai-search/configuration/indexing/path-filtering/).

This setting applies to new private case indexes. Existing built-in indexes
keep serving until explicitly rebuilt with the new source. Run the following
command from the application environment to migrate one enabled case.

```sh
python manage.py prepare_case_search --case CASE_UUID --use-r2
```

This retires the existing index, stages current eligible passages in R2, and
builds a separate private index. Search coverage returns as the new passages
are verified. The replacement uses the case's current external services setting.

For an existing prefix-only R2 index, a filter change cannot establish which
objects were already indexed. The case owner can disable and re-enable
**External services** to retire the index and build a fresh one. This also
interrupts [other external work](cases.md#external-ai-and-hosted-search).
Verify [cleanup of the retired index](#recovery-and-withdrawal).

Before migrating a case, qualify the provider in an isolated AI Search
namespace using two disposable cases with generated text and distinct
prefixes under `ai-search/`. Add enough passages to span multiple worker
pages. Verify exact inventory keys and search results at Cloudflare as well
as Pandect's citations and case authorization. For hybrid indexes, also query
with vector-only retrieval using paraphrases of known passages. Archive all
passages in one case and verify that its R2 prefix, index inventory, and
search results empty while the other case and its search results remain intact.

## Instance defaults

New instances use the configured private source. Hybrid retrieval combines native
Qwen3 Embedding 0.6B with Porter keyword matching using reciprocal rank
fusion. Receipts split into 256-token chunks with 10% overlap. The keyword
index matches all terms (AND), and the minimum vector similarity is 0.4.
Metadata filters narrow results without boosting recency or source type.

The instance default is ten results. Pandect generally asks for twice the
caller's limit, up to 50, to allow for rejected candidates. OCR, summaries,
query rewriting, similarity caching and reranking are off. Evidence chat
generates answers through the configured Agent and model. See
[chunking](https://developers.cloudflare.com/ai-search/configuration/indexing/chunking/),
[result controls](https://developers.cloudflare.com/ai-search/configuration/retrieval/result-controls/)
and [limits and pricing](https://developers.cloudflare.com/ai-search/platform/limits-pricing/).

### Applying the defaults to an existing index

Older indexes may retain OR keyword matching. Pandect uses the mode stored for
that index on each query, and index retries preserve current settings.

For an authorized operator update, match the instance to the active local index,
account and namespace. Read back its settings and capture existing item
IDs. The embedding model is fixed at creation. Changes to tokenizer, index
method, OCR or file summaries require reindexing. Send the complete
`indexing_options` object when changing it.

Verify the new settings and privacy, then update the matching local index's
`keyword_match_mode` to `and` if applicable. Verify each captured item
reaches `completed` under the updated settings. For built-in uploads without a
confirmed reindex, call [item sync](https://developers.cloudflare.com/api/resources/ai_search/subresources/namespaces/subresources/instances/subresources/items/methods/sync/)
with `next_action=INDEX` and verify completion. After interruption, read
current settings and item states before resuming. See the
[instance update API](https://developers.cloudflare.com/api/resources/ai_search/subresources/namespaces/subresources/instances/methods/update/).

## Scope, indexing and citations

The index includes active case text, transcripts, source descriptions, file and
location metadata, extracted passages, eligible findings and reports, people,
vehicles, points of interest, reported social accounts and saved possible trips.
Legacy notes on person, vehicle and place records can be indexed. Dated
[Important](cases.md#important-items) notes aren't part of this scope. Binary
originals stay in Pandect during indexing. External analysis has separate
operation-specific payloads. Run diagnostics stay with their saved results. The app checks
current finding eligibility before returning indexed matches, including when an
older receipt is still present at the provider.

Each UTF-8 receipt contains up to 2,048 Unicode characters from one source
version. New receipt filenames include an opaque signature for the specific
private instance. Existing receipts keep their original filenames. Typed
metadata supplies record kind, surface, availability time and event date
interval. Filters use the observed or occurred
time, then collection or creation time as available. Date-only message text
preserves the source calendar date. Its search date uses the collection or
creation time. Evidence chat date filters that require an occurrence time
exclude these messages. A trip uses its saved interval. Pandect keeps locators,
hashes and delivery state to verify the match and reopen the exact original
passage, attachment, record or finding.

Changes to an index with an item failure wake one indexing job. Additional
changes join the queued work and preserve any scheduled retry. A reviewed
evidence deletion marks receipts for removal in groups of up to 500 source
IDs, including uploads whose confirmation never arrived.

Pandect records usage for built-in and R2 uploads and search queries after
the index transaction commits. If a usage write fails, Pandect logs
`search_accounting_deferred` and queues a database retry with the original
receipt IDs and byte counts. Indexing can continue independently. The retry
contains no query or passage text and never sends another provider request.

With built-in storage, each case can upload four receipts at once, with privacy
and external service policy checked per upload. For multiple passages, the
worker checks up to 50 recently modified items. Each delivery checks up to two
due passages missing from that page by item ID. Other missing passages stay
pending until checked. Increasing
[local worker concurrency](background-tasks.md#local-worker-concurrency) can
reduce queue wait for independent work. The per-case limit still applies.

With R2, the worker prepares up to 64 passages at a time and reserves up to
256 upload keys per delivery. Up to 16 threads validate and write passages
concurrently. Each thread rechecks case access before every upload and can
hold one database connection. Allow for these connections per active R2
upload when sizing the worker pool. Pandect saves a separate usage record
per attempt in one transaction. An interrupted delivery replays only the
reserved keys without a confirmed write.
During initial discovery, a large case gets an early source sync after at
least 256 staged uploads so investigators can search the first results.
Pandect then stages the remaining backlog for one bulk sync. Removals take
priority in groups of up to 16 and can trigger an earlier sync. A requested
full recheck first finishes any outstanding writes and sync.

Pandect checks small changes by exact key. For large uploads it pages through
the Cloudflare inventory when that takes fewer requests. Verified passages
become searchable as the job runs. A stable scan after the job ends confirms
coverage and removals. Retrying the final pause preserves that verified scan.
The Processing panel can show many passages awaiting indexing while the
worker fills R2. Upgrading an active worker keeps its current job and
receipts. The next uploads use bulk staging automatically.

Pandect may cancel its own source job after eight minutes without a heartbeat
or a verified upload, or after an hour without new verified uploads on a bulk
job. Small jobs have a one-hour limit. Pandect rechecks the job ID, batch
description and latest activity before cancelling. If Cloudflare is running
a different job, Pandect waits for it to finish.
When a finished job reports `vectorize_rate_limited`, misses an upload, or
retains an item whose R2 object is gone, Pandect requests one fresh source
sync for that batch after a cooldown. It can retry an exact item for other
transient indexing errors and delete residual items whose R2 objects are
verified absent. A repair pass spends a retry only when it submits work or
schedules a source sync. The staged keys, retry budget and deadline carry
over to the replacement job. Verified bulk progress extends the one-day
deadline. Pandect verifies receipts and inventory
before reporting coverage or removal.
Pandect checks current case permissions before requesting a sync. It checks
that indexing is paused before staging and reapplies the pause after verifying
a batch because Cloudflare can resume indexing when a manual job starts.
During that interval the provider may still read passages already staged in
R2, even if the worker stops or the owner disables external services.
See [AI Search sync jobs](https://developers.cloudflare.com/ai-search/configuration/indexing/syncing/).

Web and workers share a PostgreSQL request budget of 3.5 requests per second
per Cloudflare account, with a burst of 24. HTTP 429 shares a cooldown using
`Retry-After` or five minutes. See
[Cloudflare API rate limits](https://developers.cloudflare.com/fundamentals/api/reference/limits/).

Interactive case search shares a separate per-minute budget before reserving
provider capacity. It admits 16 case lookups per account, 24 per case, and 36
per installation. Each case in a cross-case search counts as one lookup.
The rest of the sustained provider capacity serves indexing and retained work.

Processing uses the same per-minute limits in a separate budget for local
coverage checks. The page and its live updates share that budget. When it
runs out, indexing status and history remain available. Reload Processing in
a minute to check source and passage counts again. If the search destination
is missing or differs from the saved index, Processing shows the saved status
and recheck history. Ask an operator to check the configuration before retrying.

Passages become searchable individually after indexing completes. Queries
recheck membership, external service policy, the cutoff and exact source version and
offset. Evidence chat uses the same locators to verify quotations. Narrative
relationship suggestions have a separate passage-linked review workflow.

## Recovery and withdrawal

In **Processing → Cloudflare AI Search indexing**, see preparation, upload,
indexing and failures. Current sources can produce several passages, so the
passage count can grow during preparation. **Latest passage check** is the last
recorded status check for an individual passage. Previously indexed passages
under recheck can still supply results after Pandect verifies the current source.
An indexing request can time out while removing an obsolete passage. The panel
reports the indexing error and shows how many known passages await removal.

Source totals use the current eligible case inventory. Each original,
attachment, extraction passage, finding, report or other eligible record counts
once, regardless of how many passages it supplies. Processing groups the
sources by type and shows how many have an indexed passage, including those
with unfinished, failed or rechecking passages. The remaining sources are
pending their first passage, omitted with no passage pending, or unavailable
since indexing. These counts come from local indexing state. A finished index
does not establish that every original has searchable content or is still
available. A file may contribute only metadata.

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

Case owners and editors can select **Recheck and resync index**, including while
ordinary indexing is underway. The worker compares the current eligible case
records with the items in this case’s private Cloudflare instance. It restores
missing passages and removes obsolete copies. When the local receipt is missing,
Pandect removes a remote copy only after verifying its filename signature for
this instance. With built-in storage, it reads the item by ID and checks the
saved filename before removal. With R2, it checks keys within the case's exact
source prefix and confirms the index inventory after sync. An unsigned file
without a local receipt requires operator review.
The panel shows progress and the time of the last verified full recheck.
Later case changes queue their own updates.

The worker checks each listed item's versioned Pandect receipt, current source,
UTF-8 byte length, search filter metadata, and provider indexing status. It uses
the [item inventory](https://developers.cloudflare.com/api/resources/ai_search/subresources/namespaces/subresources/instances/subresources/items/methods/list/)
and keeps a checkpoint between pages. This detects deleted or superseded case
material and discrepancies in the listed metadata. A same-length change made
directly to a remote file under the same receipt key would require a separate
byte-for-byte comparison. Unrecognized files, incomplete provider responses and
unconfirmed removals leave the recheck unfinished.
The inventory scan can remove verified orphan files even when other passages
have unresolved indexing or deletion failures. The recheck remains incomplete
until those failures are resolved.

Deploy the migration and use the same Pandect version for web and workers
before resuming deliveries. An interrupted deletion from an earlier release
restarts inventory verification if its checkpoint lacks the exact filename.
Before rolling back to a version that predates R2-backed search, retire and
verify cleanup of active R2-backed case indexes with an R2-aware worker.
After signed uploads exist, rolling back to code that only recognizes unsigned
filenames requires a compatible private index or a rebuild from retained case
evidence before resuming search and indexing.

Receipt signatures use Django's signing secret. Key rotation preserves lookups
and retries for existing local receipts because Pandect stores their signatures.
Older signed files without a local receipt require a matching signing key or
configured Django signing fallback. Without one they require operator review.

If progress appears stuck, case owners and editors can select **Nudge
indexing**. Pandect resumes interrupted background work from its last saved
position. Work already queued or underway continues on its existing schedule.
Allow time for Cloudflare to finish indexing passages it has already received.

Archiving evidence queues removal of its indexed passages in the archive
transaction. The index worker resolves the affected analysis results once per
archive or restore and rechecks their derivatives in pages before unrelated
uploads. For an archived export this includes messages, calls, call attachments,
vehicle locations, trips and analysis based on those records. Archiving an
individual imported record also triggers checks for reports that cite it
only in an older finding and for later results that copied those reports.
Before uploading a passage, the worker rechecks the sources, including
screenshots, evidence used to confirm message times and their source exports.
Restoring evidence queues the same checks against current case records.
Archiving also restarts a failed active index.

The worker skips PostgreSQL just-in-time compilation for the query that
saves affected result IDs. Compilation alone can consume several seconds
of the ten-second budget even when only one result changes. The worker
preserves any shorter database timeout and restores the prior compilation
setting after the query.

Coverage totals describe eligible sources. They cannot confirm that Cloudflare
has removed an older passage. If an export, individual imported record or
screenshot source was archived before this fix, an earlier worker may have
skipped call attachments, screenshot messages or analysis results, even
if it had already prepared the refresh. After
upgrading web and workers, a case owner or editor can select **Recheck and
resync index** in **Processing** for each affected case. This rechecks
completed passages too.
Wait for the full recheck to finish and verify that no removals are pending.
Upgrading alone does not start a full recheck.

Renaming a person or vehicle refreshes records that render that label.
Saving unchanged record details preserves their existing search passages.
Publishing or invalidating saved trips refreshes only the affected vehicles'
trip passages. Local address-lookup progress leaves the search index alone.

During a full recheck of a built-in index, the worker can remove up to four
obsolete passages concurrently within the shared Cloudflare request budget.
If a deletion times out and Cloudflare marks the passage for removal, the worker checks the item
by ID on its next attempt. It waits while removal is pending and clears the
local receipt when Cloudflare confirms the item is gone. If
cleanup still needs attention after the retries, the Processing panel reports
it. Owners and editors can select **Resume indexing** to retry pending cleanup
and failed passages from the saved indexing position.

For an R2 batch that failed while waiting for index verification, **Resume
indexing** starts a recheck and restages passages from current eligible
records. The recheck confirms the source and index inventories before
reporting completion.

Search and upload usage records contain transferred byte counts and status.
To inspect one case, start with the read-only status command.

```sh
python manage.py prepare_case_search --case CASE_UUID --status
```

Read the status label first. A ready index also has a delivery token.
**Private instance cleanup** lines refer to retired indexes. If the case is
disabled, the command omits its active status line. Check the
[case and installation settings](cases.md#external-ai-and-hosted-search)
before attempting recovery.

- **Awaiting preparation.** Follow the [setup steps](#configure-the-production-namespace).
- **Ready** or **needs attention.** To run a full reconciliation, use
  `python manage.py prepare_case_search --case CASE_UUID --retry`. Pandect
  checks or recreates the private instance, reconciles outdated receipts and
  restores missing items.
- **Cloudflare search indexing is in progress.** Let active work finish.
  `--retry` skips queued work. Only after confirming the worker stopped,
  use the current delivery token from `--status` to replace the interrupted
  delivery.

```sh
python manage.py prepare_case_search --case CASE_UUID --confirm-interrupted DELIVERY_TOKEN
```

A superseded delivery cannot publish against a later case revision.
Upload retries keep the receipt key and availability time. The one-day polling
limit starts when an upload is attempted. A recovered receipt without a recorded attempt gets its polling
deadline when the worker first confirms its remote status. Unavailable responses
retry after 15, 60 and 240 seconds and then require recovery. HTTP 429 uses the
same retry limit and waits at least until the shared cooldown ends. Workers
resume local budget deferrals at the next eligible time without using a retry
attempt.
Items that Cloudflare rejects remain visible as an indexing failure while other
eligible passages stay searchable.

Disabling external services prevents new queries, uploads, and cleanup calls.
Pandect retires the index and retains a cleanup receipt without source text.
Re-enabling creates a separate instance and resumes eligible cleanup for the
original account. A delayed deletion cannot remove the replacement. Whole-case
deletion retains the same receipt. Cleanup can be performed for a deleted case
while the installation is online. A 404 confirms index absence. For R2, the
worker also verifies that the retired instance's source prefix is empty. For an
interrupted or failed cleanup, run:

```sh
python manage.py prepare_case_search --cleanup --case CASE_UUID
```

Omit `--case` to resume cleanup for all eligible retired indexes, including
those of deleted cases. The command skips existing cases with external services
off or deletion pending. Air-gap mode blocks cleanup for the whole installation.
Retain credentials for the original account and R2 source until cleanup
succeeds. If the installation has moved accounts, run cleanup with credentials
configured for the original account and bucket.
Search receipts and delivery records are part of the PostgreSQL backup. Restore the current
case settings before resuming workers. Use the case recovery command to reconcile current
originals after a restore.
