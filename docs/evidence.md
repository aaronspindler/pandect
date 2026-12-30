# Evidence models and original storage

Every evidence record belongs to one case. Domain apps own their evidence
models and readers. `core` owns the shared Evidence workspace, integrity and
storage, and cross-type deletion. See [app ownership](architecture.md).

For intake, start with [Add evidence](#investigator-workflow) and
[duplicate checks](#duplicate-checks). For retained records, see
[conversations](#reading-conversations), [call additions](#retained-call-material),
[location observations](#location-observations) and [previews](original-previews.md).
For administration, see [permanent deletion](#permanent-deletion),
[Django admin](#django-admin) and [private storage](#private-storage-and-deletion).

## Reading and editing evidence

When **Add evidence** starts from the Evidence collection, cancelling keeps its
filters and selected record. Opening a newly added record keeps the collection
filters. Case Search links to exact text passages in the original. **Back to
case search** restores the query and filters from a quick match or the full
results. This return opens local matches. Submit again to refresh
related results. **Back to finding** and
**Back to reply** return from cited originals to their referring screens.
A [follow-up](cases.md#follow-ups) checks the selected version again when
you open an original. If that version has changed or become unavailable,
the saved link returns to the citation and its coverage notice.
Marking an original important or opening its notes keeps the quoted text,
document page, or recording interval when the citation supplies that location.
Opening notes, marking an item or editing its details also preserves a
manually selected document page.

With a row focused, use Up and Down to move through the page and Enter to
open an original. **Back to evidence** returns to the list even when it also
appears beside the reader. Applying or clearing filters in the split view leaves the selected original
open, including a cited passage. If the selected record is outside the
current page, **Show in list** locates it in the active or archived collection.
On smaller screens the action opens the list at the selected record.
When filters are present the link explains that it clears them. Opening a
different record leaves the previous record's citation behind.

Readers keep originals beside their source-linked findings. **Findings (count)**
near the title jumps to every current finding citing the record or its attachments,
25 per page. **Info** holds provenance, integrity, saved descriptions and
a link to **Analysis history**. Expand **Show full title** or **Original
filename** to inspect long names. Owners and editors can **Edit details**,
**Analyze evidence** or **Mark important** on active evidence. **More** holds
removal from Important and archive or restore. See [marks and
notes](cases.md#important-items) and [Processing](analysis.md#retained-processing).

Text messages use a compact message excerpt, reported sender, and reported time
as their evidence-list label and reader heading. Times use the current display
timezone. A date without a clock time keeps its source calendar day and
missing times say **Time not recorded**. Excerpts take the first 80
source characters, collapse whitespace, and mark longer messages with an ellipsis.
The full original, saved title and import attribution remain available.

### Evidence packets

Use a packet to share selected excerpts. To move a whole investigation, see
[Transfer a case](cases.md#transfer-a-case).

Owners and editors can open **Evidence** with no record selected and choose
**Prepare evidence packet**. Select up to 12 active records across searches
and pages. **Important originals only**
limits the picker to active evidence marked Important. You can also open that
view from **Important items**. The separate counts show how many active
originals are marked. For a marked finding, use **Review cited originals**
to open Important items in another tab. You can inspect and mark the original
there, or clear filters and choose it directly. Notes, generated replies and
findings stay out of the packet. The picker leaves the excerpt for you to enter.

Submitting search text with **Apply filters** checks active evidence locally.
When related search is enabled, Pandect also sends the query to Cloudflare AI
Search unless you choose **Local only**. Check coverage and inspect the match
before choosing a source. Type and Important restrictions apply to both groups.
The picker takes up to 25 eligible related originals in search order, so an
older reply can appear ahead of a newer record. When one match cites
several originals, their type and record ID break the tie. Adding a
source or paging through exact matches keeps the query local.

Checking a box keeps a choice pending across pages and filters. **Checked
outside these results** lists checked originals outside the current page.
Uncheck individual records or use **Clear checks** to discard the pending
choices. With JavaScript, the live count distinguishes checked records from
records in the packet. **Add selected sources** explicitly adds all checked
originals, including those outside the page, after checking their versions.
**Selected sources** lists the originals in the packet and lets you remove
individual records. **Clear filters** keeps both pending and added sources.
If a checked or selected original changes, review the remaining choices and
reselect the changed original when appropriate. **Prepare exhibits** makes one
exhibit per source. Use the original to check wording and record a page, message or time
reference. Number each exhibit, enter the disclosure copy, and remove sensitive
details as needed. Mark it as supporting, contrary or unresolved. The packet
chronology uses the dates you enter and puts undated exhibits last.

Choose **Investigator paraphrase** for your description of an original.
For retained text or a written message of up to one million characters,
choose **Direct quotation** for exact words or **Redacted passage** for
exact words separated by `[redacted]`. Mark one to eight nonempty gaps.
The full quoted span, including gaps, can cover up to 12,000 characters.
The disclosure field accepts 6,000 characters. If words repeat, enter their
first character number, counting from one in the retained original. Check
each gap and add wording when a later passage could match more than once.
Line endings match as a browser text field represents them. The private
review counts positions in the retained original.

Before confirming a quotation, check **Private quotation review**. It
identifies the version, selected characters, omitted text and recorded
sender, source or investigator attribution when available. Highlights show
included words. Strikethrough shows the withheld gaps. The review shows up
to 600 surrounding characters on each side. Open the original at the exact
passage to read further. Check denials, changes of speaker, currencies and
later corrections. An exact match alone cannot establish faithful meaning.
If the source, attribution or selected span changes, review it again.
Only the disclosure fields and selected checksums go into the download.

Preview the complete packet, then download the self-contained HTML. The file
opens offline. To print or save as PDF, turn off browser headers and footers
in the print dialog. The text-only packet contains the reviewed titles, roles,
dates, references and excerpts, plus any retained source checksums you select.
A retained-source checksum identifies the original and cannot verify a redacted
excerpt or interpretation.

Pandect does not save the packet as case evidence or send the packet to an
external service. If the installation captures request bodies, its
[request audit](request-activity.md) can retain submitted drafts.
Use **Edit packet** to revise a preview. From the editor, **Change sources**
keeps the title and edits for unchanged exhibits while you filter, add or
remove sources. **Return to exhibits** resumes the draft. Removing a source
discards its exhibit. Drafts travel in form submissions and leaving the workflow
can lose your changes. With JavaScript, leaving a modified draft prompts a
warning. Download rechecks access and each selected source version. A changed,
archived or unavailable source requires a fresh selection and preview. The
editor keeps submitted drafts for the remaining unchanged sources.
Check the numbering and preview again before downloading. Once downloaded, the file is
outside Pandect's access controls.

#### Check for private terms

In **Prepare exhibits**, open **Check for private terms**. Enter up to
20 lines of 120 characters each. Check the exhibit title and citation even
after redacting the excerpt. A title appears in the index, chronology and
exhibit heading. One edit changes all three. Use a warning to jump to its
field, including after renumbering. Preview to check generated text, dates,
labels, selected checksums and repeated appearances. The document title
also appears in the browser tab. The list excludes private quotation context.

The check normalizes Unicode compatibility forms and case. It treats
punctuation and spaces between words as separators. For example,
`Rowan—Vale` can match `rowan vale`. `Vale` alone does not match `Valentine`.
A phrase ending one field and starting another can flag both for inspection,
even if they describe different people. Review joined spellings, fragments,
aliases, alternate scripts and identifiers with different grouping manually.
Repeated equivalent terms use the first list line.

When a list is active, review the copy and confirm what should remain.
Changing the list or preview calls for another check. Pandect never edits a
match for you. A clear list cannot guarantee anonymity. If checks are
unavailable, clear the list and inspect the whole copy manually. The ordinary
review and download work without JavaScript.

Terms and warnings live only in the current page. The packet editor and
preview keep the list in memory between steps. A session or access change
clears the private page when detected. Changing sources, reloading,
or saving or issuing a brief clears it. Re-enter terms on each new page.
Pandect still receives the draft fields and the [request audit](request-activity.md)
can retain them. Never use a disclosure field for the private list.

### Case briefs

Open **Case overview → Reports → Case briefs**. Owners and editors can choose
active originals through the packet picker, including **Important originals
only**. Add selected sources, then choose **Use selected originals in a case
brief**. To work from a reviewed finding, claim comparison or selected Evidence
chat answer, choose **Use original in a case brief** beside a resolved citation,
or open the cited original and choose **More → Use in a case brief**.
Check the exact wording and its context. The brief never copies a generated
answer, finding, private note or full original automatically. All these steps
work with external services disabled. The picker starts in local-only mode.
Clearing filters keeps that choice. Call attachments have separate checksums
and cannot be selected as packet originals. A call record covers the call
itself, excluding its attached recording or transcript.

From a packet preview, **Use reviewed exhibits in a brief** carries over the
exhibit order, citations, wording choices, redactions and selected checksums.
Confirm any quotations in context first. This opens an unsaved draft. Check
the context again before issuing a saved draft. The brief keeps a fingerprint
of the reviewed passage and attribution. It rebuilds the private context
from the current original, without saving the surrounding or withheld words
as part of the exhibit.

Start a new brief or add to an existing one. Enter the date your review covers,
your interpretation and any open questions. The cutoff is an investigator
statement about coverage. Verify the dates and gaps yourself. Select up to
12 different originals. For each, identify a page, message or time, mark
supporting, contrary or unresolved material, and enter the excerpt with the
redactions needed for disclosure. A checksum is optional and refers to the
original. Save a draft before choosing additional originals.

Case members can inspect the saved history. Each save creates an attributed
revision. If another investigator saves or issues the draft first, compare
your entries with the latest revision before saving again. Open the private
references to check source versions. Check the disclosure preview and **Issue
reviewed revision** to record your review. An owner or editor can open any
issued revision from history and explicitly download that revision as an
offline HTML packet or an [exhibit schedule](#exhibit-schedules). Names of authors and reviewers, private links and review
times stay in the case. Redact names entered in disclosure fields yourself.

On an issued revision, case members can select supporting and contrary
exhibits and choose **Start walkthrough**. Only the current selected excerpt
and its disclosure details appear. **Next excerpt** and **Previous excerpt**
follow exhibit order. An unknown or disputed date stays unplaced. **Open
private original** leaves the presentation and can reveal withheld material.
Stop presenting before following it or ending the walkthrough. **Back to
walkthrough** returns to the selected step. These keyboard-accessible pages
work without JavaScript or external services and require access to the local
Pandect server. Each step and each private source link rechecks case access
and the reviewed source versions when opened.

Selecting sources and opening the editor check the active versions. Briefs
can cite up to 16 MiB of files in total. Save, preview, issue, download and
walkthrough requests share one five-second verification budget across the
selected files. Pandect checks recorded sizes and checksums in chunks. If
verification is busy or runs out of time, retry. If the files exceed the
limit, remove a file or split the selection across briefs. The original
files remain in the case.
A changed, archived, missing or deleted exhibit blocks disclosure and the
walkthrough. A changed quotation or attribution also blocks them. Its reference
stays in history. If a source becomes unavailable while you edit, copy the
submitted fields from the form before leaving. They remain unsaved. Restore
or reselect the source and review fresh wording, or explicitly remove it in a
new revision. Earlier copies remain unchanged. As with other packets, downloaded
copies are outside Pandect's access controls. Whole-case transfers include the
private drafts, review history and unavailable references. Request auditing
can retain submitted form bodies.

#### Exhibit schedules

Review the narrative and open **Preview CSV schedule** or **Preview JSON
schedule** to inspect the exact text for that revision. Owners and editors
can download either schedule after issue. Both use the same review check as HTML
and recheck case access, current originals, file integrity and quoted context
on each download. After checking stored files, Pandect checks current access
and active evidence versions again before showing the preview, issuing a
revision or returning a file. With a private list open, check the fields in all three
formats. Shared schedule values count once per row across CSV and JSON.
Use **Revise brief** to change the latest revision. A historical revision
remains read-only.

The narrative keeps the interpretation and open questions. For a short
handoff, open its HTML offline and print with headers and footers off. For
an exhibit list, use the schedules. Each row carries the approved excerpt and
citation, including the preparer’s redactions. No draft wording, withheld
gap text, case identifiers, author names or private links are added.

| Column or JSON property | Meaning |
| --- | --- |
| `schema` | `pandect.exhibits.v1` |
| `brief_title`, `revision` | Reviewed title and issued revision number. Identify revisions within that brief only. |
| `cutoff`, `number` | Evidence cutoff as YYYY-MM-DD and exhibit position starting at 1 |
| `title`, `role`, `date` | Exhibit title, full role label and optional YYYY-MM-DD date |
| `wording`, `excerpt`, `citation` | Wording type, approved disclosure and source reference |
| `source_sha256` | Original checksum only when explicitly included |

JSON is a UTF-8 array in exhibit order. Numbers are integers. Missing optional
values are empty strings in both formats. CSV uses the same column order,
a header and double-quoted fields with doubled internal quotes. To limit
[spreadsheet formula interpretation](https://owasp.org/www-community/attacks/CSV_Injection),
CSV shows a visible `Text · ` prefix on fields beginning with a formula
marker (`=`, `+`, `-`, `@`), tab, carriage return or newline. The check also
recognizes compatibility variants and looks past leading whitespace and
format controls. Import columns as text and review changes after resaving.
Use JSON for exact wording without spreadsheet prefixes.

#### Reconstruct a review

From an issued revision choose **Reconstruct review**. **Available by** is
the recorded issue instant in UTC, including fractional seconds. The
investigator’s coverage date and reported event dates answer different
questions. For example, a log added on 13 March may describe a handover
on 12 March. That log cannot enter a review issued the night before.

The earlier view shows just that revision, its reviewer, interpretation,
open questions and ordered citations. Reviewer names use current account
labels or imported attribution. The account reference stays with the review.
Expand **Source version** to check when the original entered the case and
which version was selected. The original must still be active in this case
and match the version saved with the draft. Pandect checks the retained
bytes, the order of case creation, intake, edits and archiving, and any
quotation and attribution fingerprint. A changed speaker name, a withdrawn
attribution or a restored original can leave a gap. Check the remaining
verified exhibits individually. The title, interpretation and questions are
withheld when the full selection cannot be verified. The issued revision
remains intact.

**Compare with current evidence** checks the same originals today and, when
available, compares the most recent subsequent review of this brief. Jump to
a citation to compare its role, wording, date, source reference and any
checksum explicitly included in the brief. A new citation can refer to an
original already in the case. An omitted citation
does not establish a retraction. Unchanged support means the same cited
version and disclosure still verify. The investigator judges whether the
accounts agree. For example, a gate clock adjusted from 17:56 to 18:03 falls
after a scheduled handover at 18:00 and before a logged handover at 18:10.

To check an original before issuing another revision, owners and editors
can select up to 12 originals in the packet picker, choose **Use selected
originals in a case brief**, then **Compare without saving** next to the
brief. This opens its latest issued revision even when a newer draft exists.
**Selected now** shows the current, verified selection separately. Those
links require the selecting account and current owner or editor access.
**Show earlier review only** leaves out this selection.

For cited documents the comparison also links the earliest verifiable
completed or partial local, single-document native text run. Its recorded
inputs, method and execution route must match the result. Its start, result
and finish times must be in order. Publication can follow intake. A brief
cites the original. This comparison excludes drafts, unrelated records,
search suggestions, request history and any interpretation generated on
demand. It makes no analysis or search requests. It cannot establish who
read a record or extraction, or who drove a vehicle.

Both screens are read-only for current case members. Private source links
leave the historical view and recheck access and versions. **Back to review**
returns to the citation or selected row. **Inspect current original** can
open a different version outside the reconstruction. The same 16 MiB and
five-second limits apply across all distinct files in the comparison,
including **Selected now**.
If the comparison is too large, open the individual revisions. No history,
private links or additional material are added to downloaded packets.

## Investigator workflow

Owners/editors open **Add evidence** to jump directly to uploads, manual records,
or imports. **Upload files** accepts documents, images, and audio together.
**Add a record** offers Text, Location, Person location, Vehicle
location, Text message, Phone call, FaceTime and
[Public profile or post](#public-profiles-and-posts).
**Import records** offers vehicle locations, [call history CSVs](#call-history-csv-import),
[message CSVs](analysis-communications.md#message-csv-imports),
[HTML conversations and attachments](analysis-communications.md#message-html-imports),
[Instagram messages and attachments](analysis-communications.md#instagram-message-imports),
[message screenshots](analysis-communications.md#message-screenshot-imports) and
[public Telegram channel exports](telegram.md).
On a retained document, **More** suggests message imports for CSV and HTML
filenames. For unusual filenames, expand **Other imports** and explicitly
choose the format.
Message imports retain the originals and let investigators confirm participants
before publishing ready messages. Instagram import stages its sources privately
and creates evidence on confirmation. Cancel or expiry clears its staging.
Before submitting, check the processing notice for configured storage,
indexing and automatic analysis destinations and the material involved.
New evidence queues built-in checks and eligible checks using the
[case's configured model routes](cases.md#external-ai-and-hosted-search) after publication. Follow
progress in **Processing**.

Categories describe submitted material; parsers do not verify them. Text captures
one browser-submitted original. Upload a text file as Document to preserve exact
bytes: textareas may normalize line endings, though the server never trims or
normalizes received text.
For an offline [bank CSV review](original-previews.md#supplied-bank-csv),
turn off external services **before** adding the file as a Document.
Masking in the preview does not redact the original or its text extraction.

Add a single-message `.eml` export as a Document through either upload flow.
Pandect preserves the entire email file, including any embedded attachments, and
extracts selected headers and body text for search. Add relevant attachments as
separate evidence when you need to analyze them, with attribution to the email.
The extracted headers do not create case people or establish a sent time in the
chronology. See [email extraction](analysis-extraction.md#email-extraction).
Add a supplied `.ics` file as a Document for local
[calendar invitation review](original-previews.md#calendar-invitations).
It remains a text document for extraction. Check the configured processing
destinations before uploading private participant details.

For a [captured web response](original-previews.md#inspect-a-warc-response),
add the complete WARC as a Document. Only supply files every case member may
download. The preview hides private headers and bodies. The stored original
includes them. Check the storage destination and upload notice before sending
any file. If [request activity](request-activity.md) is enabled, installation
superusers may also have a separate copy after case deletion.

If a person location or vehicle location has no matching case records to choose
from, the form explains the prerequisite and links to **Add person** or
**Add vehicle**. People and vehicles from another case never fill those choices.

Review titles, categories and provenance before uploading. Filenames seed
titles. Browser-declared image/audio types suggest categories, with Document
as the fallback. **Shared source details** applies until you edit an individual
field, including clearing it. **Reset to shared details** restores all four
shared values for that file. Collection times use the displayed timezone.

Batches send one file at a time. Saved records remain available if another file
fails. Follow the running totals, open saved records in a new tab or choose
**Show failed files** to correct and retry a subset. If storage is full or
busy, remove that file or retry once capacity is available. Retry the frozen
submission when confirmation was interrupted. **Stop after this file** pauses
pending entries.
A reload may require file reselection. Use the single-document form without
JavaScript and **Change type** for other evidence types. See [batch states and
fallbacks](interface-design.md#evidence-creation-and-batch-uploads).

**Filter evidence** searches text anywhere in active evidence locally.
Each matching excerpt identifies its origin and highlights the exact source
characters. An ellipsis marks a cut at either end. A finding excerpt shows
only the matching field, keeping any investigator decision separate from the
finding's own text. A matching transcript or finding can link to its passage. Archived originals
are excluded from keyword matches. **Clear keywords and keep filters** retains
other choices. **Filters** for type, related person, and active or archived
state still work. Related person
matches explicit same-case links to person locations, communication parties
and [travel manifest](#travel-manifest-csv) rows.
Reader navigation retains filters and the collection paginates at 25. See
[Cloudflare search](cloudflare-search.md) for coverage.

The collection shows a title or message excerpt alongside the type and its most
useful recorded detail, such as a sender, filename, or linked vehicle. The date
and time field shows when a communication occurred, when a location was
observed, or when a file or text was collected. It retains the precision of
date-only message imports. The list still orders records by when they were added.

Use the [private readers](original-previews.md) to preview supported images,
documents, and WAV or AAC-in-M4A recordings. See that guide for format limits,
what a preview failure means, and how previews and downloads check integrity.

**Edit details** corrects metadata; stale drafts appear beside newer values
and require **Save reviewed changes**. Archiving removes an item from ordinary case
work and stops new processing that would use it. Open **Evidence → Filters → Archived**
to inspect or download the retained original. Owners and editors can choose
**More → Restore** to return it to active work. Published rows keep their own
evidence state when their source document or screenshot is archived. Restore an
archived screenshot to approve pending messages that use it.
Individual deletion requires a superuser with current case access and [confirmation](#permanent-deletion);
ordinary investigators retain evidence until owner-confirmed whole-case deletion.

### Public profiles and posts

Choose **Add evidence → Add a record → Public profile or post** or start from
a [Sherlock result](people.md#preserve-public-material). Choose **Excerpt**
for original text, **Screenshot** for an image or **Document** for a saved
file such as a PDF. Supply the actual material, the URL and the time you
collected it. A search snippet or link alone is insufficient. Confirm you can
retain and share the material. Enter the displayed author and publication time
only when visible. Use the timezone shown on the form.

Pandect stores the supplied original through its usual private intake and
[duplicate review](#duplicate-checks). It does not request a preview or visit
the supplied address. The usual storage, indexing and processing notice still
applies. **Info → Public material at intake** preserves the reported author,
publication time, collection time, original address and optional Sherlock lead
even if an editor later corrects the general source fields. The person reviewing
the account makes a separate association decision.

For two supplied organizer listings in Event JSON-LD, use
[Compare event notices](analysis-extraction.md#compare-event-notices)
to check the schedule against each source and its publication time.

For [one supplied public Telegram channel](telegram.md), use **Import records →
Telegram channel export** to check its format before retention. A retained
public document with a matching address and JSON filename also offers
**Review Telegram channel** in **Info**. Each review refers to an entry in its
original document.

A case package with public captures requires a version that supports them.
Permanent deletion of the original removes its intake record. The Sherlock
result and its independent review history remain.

For a changed public program, [check an organizer’s recording](organizer-recordings.md)
against the supplied notice. Keep the player position separate from the
event and publication times. A link by itself remains a lead.

### Duplicate checks

Document, Image, Audio, and captured Text intake compares SHA-256 against active
file and text originals in the same case. Identical bytes match across
categories, filenames, and metadata. Captured text uses exact received UTF-8,
including whitespace/line endings, subject to browser normalization. This detects
exact copies, not similarity, re-encoding, revision, or meaning; it proves neither
source identity nor truth.

Matches pause before saving an original and show up to ten active records.
**Review all matches** opens the private, paginated checksum filter in a new tab
to preserve the queue. Remove the entry or **Add duplicate anyway** to retain
separate provenance. Other files continue, and later copies check earlier
saved entries.

Single forms support no-JavaScript review, preserving details but requiring file
reselection. Confirmation binds checksum, category, case, and uploader; changed
originals require renewed duplicate review. Confirmation rechecks edit access.
Retries check an existing submission before checking for duplicates. An exact
retry returns the saved record, including after archiving. When the original,
filename or validated details differ from the saved record, the form or upload
queue shows a conflict and links to the saved evidence. Compare the entries
and use **Edit details** for corrections. **Check submission again** compares
the form against the same record and preserves any intervening edits. Changed
originals require a new submission.

These checks apply to single and mixed-file product intake for Document,
Image, Audio and Text.

## Models and metadata

[Shared models](../core/models/evidence.py) define common fields. Domain apps
own originals.

- Source/citation, URL, description, and collection time record provenance.
  Collection/upload times differ; saved descriptions remain readable/searchable.
- Checksums cover original bytes, captured UTF-8, or canonical location/communication
  JSON. They establish integrity, not authenticity.
- Archive attribution records the latest real transition, not a complete journal.
  Creation time is fixed; ordinary saves update edit time.
- Immutable submission IDs make product uploads idempotent within the case and
  uploading account. Trusted maintenance may omit them.
- At upload, Pandect retains the original filename's basename and computes the
  byte size and checksum. Its generated storage key is independent of the
  filename. Declared content type and technical metadata remain separate from
  extraction. Counts and dimensions must be positive and durations nonnegative.
  A zero duration is recorded as zero.

[Analysis](analysis.md) retains derived metadata, OCR, and transcripts separately.
Communication/location contracts follow; [vehicle imports](vehicle-location-imports.md)
own imported originals.

## Travel manifest CSV

An owner or editor can open an active `.csv` Document and choose **More →
Review travel manifest**. The local pilot recognizes one layout,
`travel-manifest-csv.v1`. Keep the original export and any separately prepared
CSV as distinct sources. Use only records you have authority to handle.

```csv
Reference,Traveler,From,To,Departure,Arrival
00087,"Lee, Mara",Harbour,,2026-07-05,2026-07-06T01:15+05:30
=2+2,"Lee, Marah",Dock,East,2026-07-05T19:00Z,2026-07-05T20:00Z
00219,Jay,East,Ferry,07/08/2026,
00310,,East,Ferry,2026-07-05,
```

1. Check the six column roles in order. **Inspect source cells** shows each
   literal, rule and reading. **Previous row** and **Next row** move within the
   same form. The header is row 1. References and names remain text, including
   leading zeros and formula-like strings. Pandect runs no formulas or scripts.
2. Review departure and arrival separately. A date (`YYYY-MM-DD`) stays a day
   without an inferred time or zone. A timestamp needs the date, `T`, a
   24-hour time (`HH:MM` or `HH:MM:SS`), and `Z` or a UTC offset through ±14:00.
   The preview shows the supplied value alongside UTC at the same precision.
   Unknown offsets (`-00:00`), fractions of a second and unzoned times
   hold the row for inspection.
   Either location can be missing. No position is inferred.
3. Rows without a reference or traveler are rejected. Ambiguous or invalid
   times, both times missing, or an arrival before departure on two zoned
   readings hold the row. Hold any other doubtful row yourself. At least one
   eligible row must remain. Each ready row starts unlinked. Choose a case
   person only if you can verify the match. For cases with over 100 people
   the pilot offers unlinked publication only.
4. Check the choices, confirm the mapping and clocks, then **Publish manifest**.
   The first publication saves all decisions together, including held and
   rejected rows for inspection. Those rows cannot receive person links. A
   retry reopens the saved result. A different submission cannot replace it.
   Keep a correction as a separate original and review it separately.

All case members can **View travel manifest** beside the source preview, even
after archive. The reader verifies the bytes and checksum before showing
results. The source cells, reviewer, current person links and reasons stay
available together. A manifest lists reported plans. It cannot establish
boarding or arrival. Person filters return the linked Document once, using
its own collection date. A schedule creates no movement or attendance event.
No external service receives the review. Normal processing and search settings
for the original still apply.

Use UTF-8 with an optional initial byte-order mark, comma separators and
standard CSV quoting. A file may have up to 32 KiB and 25 data rows. A record
may contain up to 2,048 characters including quotes and line ending. Limit each
decoded cell to 160 characters, without ASCII control characters or embedded
line breaks. A malformed file, unexpected header, blank row, wrong column
count or exceeded limit stops the entire review. Keep the original for manual
inspection. Reopen the review after a busy or interrupted read. With private
R2 media, the review limits spooling to the retained byte count and allows
five seconds for the remote read.

### Manifest qualification

The [manifest pilot](https://github.com/aaronspindler/pandect/issues/224)
addresses the [itinerary question](https://github.com/aaronspindler/pandect/issues/301)
for several travelers listed together. Compared with reading plain CSV, the
[step-through review](https://gchq.github.io/stroom-docs/docs/quick-start-guide/process/#test-the-csv-splitter)
puts a source value beside its interpretation. On the generated example, row
2 retained the unknown destination and date-only departure. Its arrival read
19:45 UTC on the previous day. Linking Mara left Marah unlinked on row 3.
Row 4 remained ambiguous and row 5 lacked a traveler. Two rows qualified,
one was held and one rejected. This qualifies only the fictional layout.
No real carrier export or time saving was established.

Defer relationship tables until a supplied example shows how reviewers
distinguish endpoints, direction and unsupported labels. A shared traveler
reference cannot supply those rules. No recurring workbook, JSON example or
custom relation vocabulary was provided. Record a concrete question,
authorized example and expected readings before adding those formats or
[reusable mappings](https://github.com/aaronspindler/pandect/issues/230).

## Communications and retained call material

Manually added **Text message**, **Phone call**, and **FaceTime** records require
existing same-case sender and recipient, possibly the same person. Messages capture
one original, not a thread. Optional **Sent at/Call started at** records reported
event time separately from collection/upload. Calls accept optional duration such
as `00:01:30`: zero is valid, blank unknown. Time, duration, and identity are not inferred.

Forms/display use the labelled [account/device timezone](cases.md#account-settings);
stored instants/canonical downloads use UTC. Date-only messages keep the
reported day in the conversation list, reader, original and message selectors.
No time or timezone conversion is applied to that day.

Participants, event time/duration, and message text are immutable. Display names
follow current person records; retained UUIDs preserve original, unverified
associations. Product/admin forms and normal validation/saves enforce same-case
participants. Either link protects individual person deletion, including archived
evidence; whole-case deletion removes both.

### Call history CSV import

From **Add evidence → Import records**, choose **Import call history CSV**.
Choose the CSV file and continue. For a CSV already retained in the case, use
**Import call history CSV** from its Document actions. **Cancel** returns to
the selected Document or to Add evidence with its filters and selection.
The prepared review keeps the Add evidence return link across pages, saved
choices and publication. The uploaded CSV stays in Evidence if you leave
during source review.

In source review, select an existing line or account or expand **Use a new
source instead** and enter a label. Supply exactly one source.
Source labels are unique within the case regardless of capitalization.
Pandect defaults the export timezone to your account timezone, or
`America/Toronto` when the account has no timezone. Use **Change export
timezone** if the CSV uses a different zone. The source identifies which
exports came from the same line or account. Its case person link is optional.

Use a UTF-8 CSV with the fields `Call type`, `Date`, `Duration`, `Number`,
`Contact`, `Location`, and `Service`. The supported export reports
`Incoming` or `Outgoing`, a timestamp such as `2026-11-25 07:00:00`,
and a duration such as `00:01:30`. The import recognizes Phone, FaceTime
Audio, and FaceTime Video. It keeps source wording, including service
suffixes. The import accepts up to 20,000 rows and 16 MiB, subject to the
configured upload limit. Zero duration is retained as zero. The export supplies
no separate call outcome, and contact labels and numbers are reported information.

#### Carrier call detail

Check the provider's record key and clock conventions before mapping columns,
as in [SWGDE's historical cell site guidance](https://www.swgde.org/documents/published-complete-listing/17-f-001-5-0/).
Retain the provider original and key as Documents if preparing a separate CSV.
Pandect recognizes one normalized voice-call handoff by its header. It makes no
assumption about a particular provider's native layout or the phone's location.

Use a UTF-8 comma-separated file with these exact headers once each, in any order.

```csv
Source number,Calling number,Called number,Date,Duration seconds,Direction,Tower,Cell,IMEI,IMSI
+12025550100,202-555-0111,+12025550100,2026-10-07 10:20:30,90,Incoming,T12,,,
```

- Use one source line per file. The source number must match exactly one of the
  two parties. Use digits with an optional leading plus and common phone
  separators. Leave a withheld opposite number empty. Only normalized comparison
  values group rows. Source wording stays in the CSV and row details.
- Give a local `YYYY-MM-DD HH:MM:SS` in the reviewed export timezone and
  0–359999 whole seconds. Use `Incoming` when the source is called, `Outgoing`
  when calling, or `Unknown` when direction was not reported. The calling and
  called columns determine party roles even when direction is unknown.
- Leave missing fields empty. Tower and Cell are reported text. Optional source
  IMEI and IMSI are digit strings of 1–16 and 1–15 digits respectively, including
  leading zeroes. They establish neither device ownership nor a location.
- Both profiles allow an optional UTF-8 BOM, 20,000 data rows, 16 MiB (or the
  smaller upload limit), 4,096 characters per field and 65,536 per CSV record.
  Mixed source lines, conflicting nonempty device values for the same instant,
  inconsistent directions, clock gaps and repeated local times stay in review.
  A usable clock and device value can flag a conflict even when another field
  on the row fails validation. Check the line against the selected source.
  Review duplicate candidates within
  this file and earlier exports before confirming the totals. The first matching
  row in this file anchors any later copies. Saved person links remain separate.
- IP data records require separate qualification of session clocks, addresses,
  mapping and provenance. This profile covers voice calls only.

#### Review and publication

Pandect retains the exact original at upload. Background preparation builds a
paginated review. Under **Person matches**, the first section lists numbers with
a unique match to a case person's phone number. The remaining reported
identifiers follow, ordered from most to fewest source rows. Matching ignores
spaces, parentheses, hyphens, and periods, and treats a ten-digit North American
number as equivalent with or without `1` or `+1`. Section placement follows the
available phone match even after you save a choice. If a person edit moves a
group while your review is open, your choice still applies to its original
identifier. The counts cover the entire file, including ambiguous numbers and
identifiers you deliberately left unlinked. **Save choices** saves the current
page. **Apply remaining unique matches** saves this page and accepts the other
unique suggestions across all pages. Both preserve saved corrections, deliberate
blanks and exceptions made in **Source rows**. If an accepted suggestion stops
matching a unique case number, Pandect returns it for review before publication.

The review flags possible repeats in distinct exports from the same source.
Inspect both sides, then keep or skip the flagged rows with individual
exceptions. Both originals and the skipped rows remain available for review. Rows
with ambiguous or nonexistent times stay in review with the original clock and
reason while ready calls publish. **Publish calls** saves the page and shows
how many calls have a linked or unlinked participant across the whole file,
after row exceptions and overlap choices. Unsaved suggestions on other pages
stay unlinked. Check the source line, skipped and held counts, then choose
**Confirm publication**. The result lists published, skipped and held totals.

If progress stops, open **Check interrupted processing**. **Check and retry
import** checks the current attempt and leaves active work running. After the
last attempt, **Check final attempt** marks interrupted work as failed. Ask
the operator to check any pre-upgrade attempt with an uncertain status.

**Call patterns** shows total and median known durations in hours, minutes and
seconds, including fractional seconds. **About this report** and **Record
details** retain raw seconds. Unknown and zero durations are counted separately.

Each published call appears in **Evidence** and **Chronology** and links to its
source row. Calls can appear with either or both people unlinked. Evidence
shows the source line or account and the reported identifier or **Unknown
caller** where applicable. A case owner or editor can choose **Link a person**
from the call's reader. The link records the investigator and time separately
from the source row and checksum. Case person filters use these explicit links.
Pair-based analysis requires two linked people.

### Reading conversations

In the case navigation, open **Conversations**. Owners and editors can use
**Add text message** or open **Import messages** for CSV, HTML, Instagram and
screenshot imports. Press Escape to close the import menu. When people share a name,
use the distinguishing details in the person choices before linking records.

The list groups imported Instagram threads under
**Instagram**, with links to its original JSON pages and attached evidence. Open
**JSON source** on a message to verify the original object and its page checksum.
See [Instagram message imports](analysis-communications.md#instagram-message-imports)
to start a review or supply missing files for a saved thread.

**Person pairs · All channels** groups active direct messages in either
direction, with 25 pairs per page. Counts and latest times include Instagram
alongside other channels. When exact copies or confirmed matches share a
timeline row, the reader shows both the number of active records and the
grouped row count. Open a pair for the chronological transcript,
50 messages per page, with unknown times last. Longer messages show excerpts
with a link to the full original. As you scroll toward earlier or later messages,
the reader starts loading the next page before you reach the edge. You can also
use the earlier and later links without JavaScript or after a loading failure.
If the active messages change, reload the conversation before loading more.
Open CSV and HTML group messages from the import result or **Evidence**. **Info**
shows the retained export, source row and sender details. Archived attachments
show a count and a link to **Browse archived evidence**. Their names and
thumbnails stay out of the conversation.

#### Voice notes and writing searches

In a conversation between two people, owners and editors can choose **Add voice
note**. Select the reported sender and recipient, enter the sent time if known,
and upload the original recording. The note appears in the transcript at the
reported time, or with the undated messages if no time was supplied. Its details
show both participants and play
[supported WAV and M4A recordings](original-previews.md#recordings).
Open the linked Audio evidence to download the original, including formats that
do not play in the browser. A voice note counts as a message but has no message
text to search or use in writing analysis. The recording follows the case's
ordinary [audio processing](analysis.md#retained-processing) settings.

To investigate an unknown contact, choose **Find similar writers**, select the
contact's side of the conversation and use all or some of their outgoing
messages. On eligible text messages, **Analyze evidence → Find similar writers** starts
with that message selected. Screenshot messages and image-only messages do
not offer this shortcut.
The [case-wide writing search](analysis-communications.md#find-similar-writers)
ranks other case people using writing from outside the studied conversations.

#### Estimate SMS cost

Owners and editors can open **Conversations → Estimate SMS cost**. Check
that **Sender and route** matches the limits for the sender you plan to use.
Once the page opens, calculations work offline. The text, names, link and
rate stay in the tab, including when external services are disabled.
The page never requests a recipient number, opens a link, authorizes contact
or sends a message. **Clear estimate** or leaving the page clears the draft.
The normal [request audit](request-activity.md) can record the page visit.

1. Enter the wording exactly as intended. Optionally use `{name}` and enter
   one replacement per line, up to 20 lines of 120 UTF-16 units each.
   Use `{link}` for the final link. A space or line break in the link stops
   the estimate until you correct it. Other braces and inserted text are
   literal. The original wording stays editable. The browser uses one line
   feed per line break. Automatic substitutions are off.
2. For an amount, enter a rate per segment, a three-letter currency code and
   optionally the plan or quote that supplied the rate. Use a decimal point
   and up to eight decimal places. The cost multiplies whole segments by
   the entered rate without rounding to cents. Carrier fees, taxes and
   number rental are excluded. Changing the route clears the rate and its
   source. A missing or invalid rate leaves segment counts available.
3. Inspect each final text. With several names, mark the messages you have
   reviewed to include them in the total. Each line represents one estimate,
   even if a name repeats. Editing the inputs clears the review.

The [Twilio SMS limits](https://www.twilio.com/docs/glossary/what-sms-character-limit)
give these examples. A longer message uses the multipart capacity from the
first part. For example, 306 ordinary letters take two standard segments
and three toll-free segments to the US or Canada.

| Encoding | One part | Standard multipart | US or Canada toll-free multipart | Estimate limit |
| --- | ---: | ---: | ---: | ---: |
| GSM-7 septets | 160 | 153 | 152 | 1,600 |
| Unicode UTF-16 units | 70 | 67 | 66 | 700 |

A [GSM-7](https://www.twilio.com/docs/glossary/what-is-gsm-7-character-encoding)
extension such as `[` costs two units. A single character outside that
alphabet switches the entire message to Unicode, where `[` takes one unit.
Pandect groups combined characters like the
[provider’s calculator](https://github.com/TwilioDevEd/message-segment-calculator/blob/e33012a18fc5acf6819f942c4b47b2af0b221779/tests/index.test.js#L69-L107).
For instance, a two-unit emoji after 66 ordinary letters moves to the next
standard Unicode part if the message is multipart. Unused space can add a
segment. Use **Count segments manually** without JavaScript or browser
support for Unicode character grouping. Confirm actual billing with your
provider. Other routes, automatic rewriting and messages outside these
limits need a separate check.

#### Compare two conversations

On a wide desktop, choose **Compare with…** in the Messages reader to open
another conversation from this case beside the one you are reading. The pairs
can have different participants. Scroll either pane, or focus it and use the
keyboard. As you skim, the other pane follows the closest recorded time and
shows how much earlier or later it was. Outlines mark the two messages whose
timestamps are being compared. If it needs to load a match, you can
keep scrolling and it catches up to the message you are reading. If two messages
are equally close, it follows the earlier one. A time match helps you read the
two records in order and does not establish a link between them.

When a message reports only a date, comparison follows the same calendar day
where possible. A transcript containing only dates can also match this way.
These day-level comparisons leave the messages unmarked.
If that day is missing or the message has no date, the other pane holds its
place. **End comparison** returns to your place in the first conversation,
keeping your search and any link back to the page that cited the transcript.

Use **Jump to date** above the two panes to choose a displayed date from either
conversation. **Go** moves each pane to its first message that day. If only one
conversation has a message that day, the other keeps its place. Scrolling either
pane resumes time matching from that position.

#### Search messages and jump to a date

On narrow screens, **Find in chat** and **Jump to date** open their fields
on demand. Press Escape to close an unused field. Active searches, selected
dates and validation errors stay open. Without JavaScript both forms remain
available.

**Search messages** finds literal text in active message bodies across pages,
ignoring case and counting each matching timeline row once. It works with
external services disabled. The search opens directly at the first highlighted match.
**Previous match** and **Next match** jump to the highlighted text in another
matching message, with nearby messages available for context. A long matching
message shows the excerpt around its match. From the matching original, choose
**Back to conversation match** to return to the search and selected message.
**Clear search** keeps your place.
Use the earlier and later links for more context, or scroll away from the match
to resume automatic loading.
Ctrl+F and Cmd+F still open your browser's Find tool.

**Jump to date** lists the conversation's displayed dates across all pages and
opens the first message on the selected local day. An import that supplies
only a date uses its original calendar day and is labeled as having no reported
time. On **Sessions & summaries**, the jump opens the first saved session with
a message that day. Use **Messages** to read dates outside saved sessions.

Screenshot messages can show **Estimated date** or **Estimated sent time**.
An estimated date appears after timed messages on that day, in screenshot order
within an import. An estimated date and time places the message at the labeled
time in the reader. Chronology and session timing use recorded clocks. Automatic
comparison alignment uses recorded times or reported calendar dates.

#### Original messages, copies and matches

The **Messages** tab opens by default and combines all exports and individually
retained messages. A direct message linked to several exports appears once, with
each row available under **Info → Imported source context**. A new export links
only to an active message supported by an active export with a verified unique
native ID. Verification covers the entire file, including excluded rows. Older
exports without this verification keep their original messages. The reader still
groups older, separately retained copies when their exports supplied an
unambiguous matching native message ID and the same original wording,
reported sender, recipient, and known time. Conflicting service identifiers,
matching IDs across WhatsApp and other export formats, and ambiguous repeats
remain separate. A new export retained separately leaves existing groups of
older copies intact. Use **Show retained copies** to inspect each original's export,
row and findings. Mixed-source transcripts include a short
source reference per message. The reported participants alone do not establish
native thread identity or a complete exchange.

Select a message to open **Message details** with the message text or an
excerpt, reported participants and time when supplied. **Open evidence** shows
the full retained original. Close the panel to return to it. **Message source**
shows the export and row, collection details, or links to the exact regions in
retained screenshots. Screenshot details include the app, the time source when
available, and who confirmed or estimated the time. For CSV and HTML imports,
**View source metadata** jumps to **Imported source context** in Info, with
the original export and row. CSV imports retain native IDs, reactions, status
and attachment references without fetching attachments.

An investigator can confirm that a screenshot message matches a message from
an export or an earlier screenshot review. **Messages** and comparison show
the resulting group once at the existing entry's time and position. **Match
details** shows the retained messages, their clocks, and any differences.
Open a source to inspect its exact export row or screenshot regions. Search
matches wording from any active source in the entry. Owners and editors can
use **Remove match** to show a screenshot message separately again. Saved
Daily and session analysis cite their original source records.

#### Sessions and summaries

Messages cited together in a saved inferred session share a colour.
**Session starts** and **Session ends** mark its first and last cited messages.
Expand **Inferred session** for the finding link and its boundary reason.
Uncoloured messages can fall outside the analyzed selection. **Multiple groupings**
means saved sessions disagree about membership. Expand it for the alternatives
and a link to the full paginated list when there are more than 25.
Missing messages and overlapping topics can affect any inferred boundary.

Switch to **Sessions & summaries** to browse saved groupings for the pair in
chronological order, 25 per page. Identical memberships appear once. Distinct
groupings can overlap. **Show messages** expands the saved messages in order,
50 at a time, with source references, bounded excerpts and links to the
originals. When a saved report covers the full session, a short AI suggestion
appears by default. Open **Full summary** for the saved statements and
**View cited report** for the complete report.
Owners and editors can **Request summary** for a session when an eligible
service has yet to summarize the exact grouping. **Summarize missing sessions**
opens a review of up to 50 saved sessions per page. Submit eligible groups from
that page and follow the batch in **Processing**. Owners and editors can use
**Group this conversation** at any time to review and regroup the pair’s active
messages. The new revision retains earlier interpretations. **Grouping details**
links delayed replies to the earlier messages that explain their inclusion.
Long sessions stay together across pages. **View summary coverage** shows which
ranges have a saved report or still need a summary. See
[communication analysis](analysis-communications.md) for the matching rules.

#### Findings and source context

The message panel shows up to three **Findings** previews, and **More
findings** opens the complete paginated list. **Conversation findings (count)**
above the transcript shows session results and findings that cite several sources.
**Show message** opens the citation. Results label AI suggestions, partial
coverage and citations outside the conversation. The reader withholds content
when analyzed sources have changed or become unavailable. Reading never queues
analysis.

**Open evidence** shows original, findings, integrity, native reply/thread links,
and actions. **View in conversation** returns to that message with details open,
beyond page one, preserving the conversation-list page.
Message citations opened from Case Search or Evidence chat also provide a link
back to the filtered search or the cited reply.

**Info → Imported source context** independently paginates native-thread messages
and reply candidates at 25 in source order, covering the complete same-case/export
population. Native IDs/multiple reply matches remain unverified references.
When a CSV supplies both a parent reference and quoted text, [compare the
reply excerpt](analysis-communications.md#compare-a-reply-excerpt) with the
parent and any supplied earlier wording in that export.

#### Daily breakdown

In a conversation between two distinct people, open **Daily breakdown** for
each date between the first and last dated message. Each row shows how many
active transcript messages each person sent, including zero. Counts follow
the transcript's rules for copies across exports. The case reporting timezone
defines the day. Imports with a recorded date and no time keep that date.
Messages without a date appear in a separate count. Select an active date to
read its messages.

When the owner [enables automatic daily reports](cases.md#conversation-reporting-timezone),
Pandect automatically prepares a short AI paragraph on the day's main topics
and recorded outcomes. Each sender gets a sentiment label describing their
wording. Labels are **Positive**, **Neutral**, **Negative**, **Mixed**, or
**Unclear**. A sender who sent nothing gets a dash. Use **Summary sources** to
open the cited messages. When the day's messages change, the counts update and
the row shows that the analysis needs refreshing. Owners and editors can retry
a failed day from its row. Days without usable text or beyond the analysis
limits show insufficient coverage.

### Retained call material

Calls may contain no content, transcript, one audio file, or both, saved atomically.
Owners/editors later **Add transcript or audio** as a new `CallEvidenceAttachment`:
case, UUID, uploader, creation time, case- and uploader-scoped submission ID,
checksum, exactly one
phone-call/FaceTime parent, and transcript/audio/both. Attachments cannot be edited,
replaced, archived, or deleted individually. Corrections append material; earlier
content remains. Archived calls retain their additions. Restore the call before
appending more material. Viewers can inspect and download retained material.

Transcripts preserve received text without trimming, subject to browser line endings;
they are supplied material, not verification/automatic transcription. Requests
accept one file up to 1 GiB and supplied text up to 10 MiB UTF-8.
Calls use ordinary forms. Uncertain submissions retry the original ID/content;
new additions need new IDs. Failed file submissions may need reselection.
Opening the attachment form from filtered Evidence preserves that collection
through Back, Cancel, and save. Save returns to the new retained material.
After following a citation to a call, marking it Important or returning from its
notes keeps the current recording or attachment page and the link to the citing
screen.

### Communication downloads and checksums

**Download original** on a message or call returns the canonical UTF-8 JSON
used for its checksum. Keys are sorted, separators are compact and Unicode is
unescaped. A recorded instant uses UTC ISO format. A missing instant is null.

| Record | Schema and contents |
| --- | --- |
| Direct text message | `pandect.text-message.v1` includes sender and recipient UUIDs and the original body. |
| Group message | `pandect.group-text-message.v1` includes the sender, body and `group_source_id` in place of a single recipient. |
| Voice note | `pandect.voice-note.v1` links the sender and recipient to the Audio evidence ID and SHA-256 in place of text. |
| Manually added call | `pandect.phone-call.v1` and `pandect.facetime.v1` include participant UUIDs and duration in integer microseconds or null. |
| Call history CSV | `pandect.phone-call.csv.v1` and `pandect.facetime.csv.v1` include duration, the raw row, row number, document ID and SHA-256, source ID and label, parser version and timezone. Investigator links to people stay separate. |

Image-only messages include an `image_source_anchor` linking the message to
its source row. Download the linked image or audio evidence for the file bytes.

Adding material leaves the original call checksum unchanged. Each addition
has its own `pandect.call-attachment.v1` record with the case, parent call,
transcript and any audio metadata and byte checksum. Choose **Info → Download
attachment record** for the JSON. **Download transcript** returns the supplied
text as UTF-8 and **Download audio** returns the original bytes. Download routes
recheck access and parent membership, use private/no-store and `nosniff`, and
expose no storage URLs. Collection search covers participants, contacts and
audio filenames without duplicating calls for multiple matching attachments.

The three communication models use scoped admin. Calls show read-only additions
without storage URLs. **View on site** opens the existing record's Evidence
reader. Attachments have no standalone admin. Case-admin deletion additionally needs
`phone.delete_callevidenceattachment` when attachments exist.

## Location observations

**Location** captures an address/coordinate pair; **Person location** adds an
existing same-case person. Both inherit source name/URL/description, collection
time, uploader, checksum, and archive attribution. Forms and normal validation/
saves reject foreign people.

Addresses retain up to 20,000 characters without trimming. WGS84 coordinates use
six decimal places: both latitude (-90–90) and longitude (-180–180), or neither.
A non-whitespace address or pair is required; zero is valid. Optional **Observed
at** records reported time separately from collection/upload. Unknowns remain
unknown; maps/analysis distinguish reported positions from estimates.

Address, coordinates, time, and person are immutable. **Edit details** corrects
metadata; corrections to observations need new records. Display names follow
current people, with UUIDs preserving the original unverified association.

**Download original** returns hashed canonical UTF-8 JSON: sorted keys, compact
separators, unescaped Unicode, six-place coordinate strings (positive zero), null
missing coordinates/times, UTC ISO observation time. Schemas are
`pandect.location.v1` and `pandect.person-location.v1` (adding `person_id`). Editable
metadata, including Source, is outside the checksum. Authorized viewers can read/
download archived observations.

New vehicle observations normalize signed zero speed to positive zero before
hashing to match PostgreSQL; existing originals/checksums are not rewritten.

Downloads use `application/octet-stream` and attachment filenames for consistent
browser saving, including Linux WebKit. Location/communication/attachment records
retain `.json` names/canonical bytes; text/transcripts retain `.txt`/UTF-8.

Person-location links protect individual person deletion even when archived;
whole-case deletion removes both. There is no shared concrete location table.
Individual evidence deletion follows the superuser workflow below.

## Permanent deletion

Superusers with current case access choose **More → Delete evidence** without
requiring staff status; admin additionally requires active staff. Ordinary staff/
model permissions are insufficient. Superusers cannot access/delete inaccessible cases.

Confirmation names the target, explains file/derivative removal, and requires a
checkbox plus CSRF-protected POST; GET never deletes. It works without JavaScript.
Cancel returns to the reader; success returns to Evidence with filters retained.
The inventory covers every affected source, derivative, import/review, analysis,
and file, with IDs/filenames/checksums, 50 entries per page, and complete private
JSON. Signed confirmation binds user/case/target/inventory; changes require review again.

For individual evidence deletion, Pandect checks up to 10,000 total rows across
selected originals, dependency candidates, and inventory entries. The inventory
can use up to 16 MiB. If either limit would be exceeded, Pandect blocks the
request before confirmation. The [admin bulk workflows](#django-admin) have
their own limits.

Deletion removes original/call content, every selecting run (including attachment
sources), results, linked historical decisions, search text, files, and dependent analysis. Multi-source
runs disappear entirely; unrelated originals, people, vehicles, and analysis remain.
Deleting either source of a [date review](chronology.md#review-possible-event-dates)
removes the dependent decision. An earlier decision stays historical.
Deleting the image, schedule or report removes each dependent
[assignment review](chronology.md#check-assignments-at-an-image-event).
A superseded review remains historical.
Deleting a selected call, a cited trip member or the extraction's original
also removes the [saved time comparison](chronology.md#compare-times).
Passage author assignments follow the source through deletion. A retained
assignment can block deletion of the person it identifies.
The inventory identifies [follow-up](cases.md#follow-ups) citations to affected
originals and findings, including completion evidence. The task and its history
remain, with the affected citations unavailable.
[Working sets](cases.md#working-sets) keep unavailable references after
permanent deletion. The inventory includes each affected set and position,
including those referring to findings on the deleted source.
The inventory includes Evidence Chat turns that used a deleted source, result,
review reason or note, plus follow-ups, match rows and related Important marks
and notes. Pandect follows citations of notes on those replies into other
conversations, including their later follow-ups. Removing the first turn also
removes the chat. Deleting a message that retires a saved session includes
turns that selected that session, even when the message falls outside the
selected range. Affected Cloudflare passages include notes, reviews and
shared passages containing a removed message. Remaining messages can be
indexed again without the deleted text when external services are enabled.
Deleting a travel manifest Document removes its review and traveler links.
Retained links block individual person deletion, including on archived CSVs.
Source-document deletion also removes imported observations, calls, batches,
staged rows, and source context, including archived derivatives. A direct message
with a surviving export stays in evidence. If its primary source is deleted,
the inventory identifies the replacement source, affected hosted search passages,
and saved sessions tied to the removed row. Pandect refreshes those passages
from the surviving source, preferring an active export, and clears any generated
description of the deleted row. Investigator-written descriptions are preserved.
A message with no surviving export is deleted. Retained-run
references to removed prior runs are cleared and inventoried as updates.
Deleting a miTrail Detailed History CSV removes its GPS links. Each linked
address observation keeps its own source CSV as its original evidence.
Deleting vehicle observations removes trip generations that used them, including
historical generations. Trips need preparation again when deletion removes an
active observation or a current generation. An archived observation used only
by older generations can be deleted while the current trips stay available.

Deleting a conversation HTML inventories its message links and imported attachments.
A message supported by another export survives. When the surviving export
records a different time, the message details show it alongside the original
transcript time. A shared attachment retains its remaining source links. Deleting
the last attachment of an attachment-only message also includes that message in
the confirmation inventory. Archiving an attachment hides it from the active
transcript. Restoring it makes it visible again.

Deleting a public Telegram channel document removes its post decisions,
including earlier person links. Other captures and separately retained media
keep their own records.

Deleting an Instagram message or source page also removes pending supplements
for its thread. The confirmation includes staged uploads and any reserved
publication copies, even if a failed import stopped before writing them.
The worker skips an old publication request after the review is removed.

Permanently deleting a voice note's Audio original includes the note in the
confirmation inventory. Deleting the note includes its Audio evidence and file
unless they also support a surviving imported message.
Archiving the message removes it from the active transcript. Archiving just the
recording leaves the note in the transcript and labels its audio as archived.

Screenshot deletion removes saved reviews that selected the screenshot and its
message region links. The inventory includes a published screenshot message
when deletion removes its last source region or the evidence used to confirm
its sent time. When another region preserves the message, the inventory still
includes chat turns that cited the deleted screenshot and their follow-ups.

For a confirmed conversation match, the inventory includes the affected
memberships and the surviving message that will set the group's position.
Pandect calculates that survivor after checking all dependencies, including
screenshot messages that use a deleted message as their confirmed time source.
An active retained export copy can preserve the original position. Otherwise
the first surviving active member supplies its own time.

Daily reports record their source message IDs. Older over-limit reports omitted
those IDs. The deletion inventory labels a **possible source match** when the
message existed by the report's last save and matches its participants and
calendar day in the original reporting timezone.

`core.evidence.deletion` checks the full cascade before exposing private names and
again under the case lock. Inconsistent cross-case links block without exposing
foreign material. Product/admin share this service and record admin history.
Database deletion is atomic; unplanned ORM deletion still meets model `RESTRICT` links.

The case lock serializes deletion and analysis/import publication. Removed queued
jobs become no-ops; running jobs cannot recreate sources/publish derivatives.
Files are cleaned after commit, and rollback retains them. Larger review pages
can use the investigator's short-lived reviewed inventory while the case activity
revision remains current and no analysis or chat turn is running. Adding or
removing search outlines advances that revision. The worker expires these
review pages. The final confirmation always rebuilds the complete
inventory under the case lock. See [file cleanup recovery](#private-storage-and-deletion).
Deletion does not remove backups or external-provider retention.
An installation can also retain an independent copy of a search or upload in
its [request audit](request-activity.md). Superusers can inspect that copy after
evidence or case deletion until they explicitly delete the request record.

## Django admin

In `/admin/`, find the model under its domain app, such as **Document** or
**Image**. The [shared case and role requirements](cases.md#django-admin) apply.
People, vehicles, import batches, and source documents must match the evidence
case. Admin/product exclude inconsistent maintenance-created records. Owner-only
case deletion counts all case evidence without exposing inconsistent source details.

Creation assigns the operator as uploader and queues the usual checks for the
new original. Forms share file/text limits and preserve
untrimmed originals/addresses. Existing originals, case, uploader, integrity,
imported values, and saved descriptions are read-only. Declared technical metadata
remains editable. **Is archived** records real transitions' operator/time; admin
history is not a versioned evidence journal.

Filenames expose no storage paths or URLs. **View on site** opens the evidence
reader for that record, which requires verified email. Individual deletion
requires a superuser with case access and [confirmation](#permanent-deletion). Admin confirmation
shows counts by record type, stored-file totals, and affected cases instead of
listing every item; the complete private JSON inventory is optional. Case-admin
deletion requires ownership/contained-model permissions and post-commit cleanup.

On the **Text message evidences** list under **Phone**, use **By sender** for
outgoing messages, including group messages, or **By conversation pair** for
direct messages between two people in either direction. Filter choices show
the case name and include person IDs when labels would otherwise match.
Combine either filter with **Is archived** to narrow the selection.

To remove a whole conversation, open any of its messages in admin and choose
**Delete conversation messages**. For a direct conversation, this includes
both directions of the reported pair in that case, including archived messages
and copies from other exports. For a group message, it includes all group
messages from that message's export, including archived messages. The review
includes source links, dependent findings and analysis, saved groupings and
daily reports for the direct pair, and affected chat turns. Original exports,
source screenshots, and files shared with surviving messages stay in the case.
Importing a retained export can create its messages again.

An active, verified staff superuser with case access can use this action in
any deployment. Choose **Prepare deletion review**, then refresh its status
until the worker shows the counts and full JSON inventory. Check the confirmation
box and choose **Permanently delete conversation messages**. The worker checks
access and rebuilds the inventory under the case lock. A changed inventory
requires fresh confirmation. Deletion commits as one transaction, and file
cleanup follows commit. Reviews expire after 24 hours. The worker allows up to
250,000 inventory work rows and 64 MiB of inventory. It stops before deleting
anything if either limit is exceeded.

When Django `DEBUG=True` (`DJANGO_DEBUG=true`), evidence lists also offer
**Delete selected evidence (DEBUG only)** to superusers. Select records of one
evidence type, choose the action, review the summary, check the
confirmation box, and choose **Permanently delete selected evidence**. The action
supports selected rows or all records matching the current list filters, across
accessible cases. The summary shows selected evidence, total records, and stored
files per case, plus record-type totals across the selection. Confirmation and
the optional complete private JSON download work without JavaScript. The server
still rebuilds and verifies the complete inventory before deletion.
Bulk reviews allow up to 250,000 work rows and 64 MiB of inventory across the
selection. Jobs that exceed 10,000 work rows continue in the background after
confirmation. The status page shows progress and the outcome. The worker rechecks
current access and the full inventory for the reviewed records. Records that
later match the original filters require a new selection. A queued request
expires if it waits more than one hour to start.

The whole batch is atomic. Changed selections or inventories require fresh
confirmation. File cleanup follows commit. **Delete selected evidence** is
unavailable with `DEBUG=False`, including submissions from a previously opened
confirmation page.

## Creating and editing records

For normal intake use [Add evidence](#investigator-workflow). This developer
example writes rows and a file directly, bypassing the intake workflow and its
automatic processing. Use a disposable database and media store with synthetic
data. In `python manage.py shell`, first resolve a test `case` and an authorized
`actor`.

```python
from django.core.files.base import ContentFile
from document.models import DocumentEvidence
from text.models import TextEvidence

document = DocumentEvidence(
    case=case,
    uploaded_by=actor,
    title="Source statement",
    source_description="Synthetic contributor example",
    file=ContentFile(b"Synthetic source statement.\n", name="statement.txt"),
    declared_content_type="text/plain",
)
document.full_clean()
document.save()

text = TextEvidence(
    case=case,
    uploaded_by=actor,
    title="Original source excerpt",
    body="Exact original wording.\r\n",
    language="en",
)
text.full_clean()
text.save()
text.source = "Interview excerpt"
text.save(update_fields=["source"])
```

Creation calculates integrity, ignoring supplied checksum/size/filename. Files
must be nonempty named Django file objects, never storage paths/reused `FieldFile`.
Hashing reads 64 KiB chunks and restores position; text remains unchanged.
Trusted callers may retain duplicate originals; product intake requires review.
Retained file originals and call audio share limits of 16 GiB and 10,000 files
per uploader, 32 GiB and 25,000 per case, and 256 GiB and 500,000 per installation.
The filesystem backend also preserves 2 GiB of free space on the media volume.
Captured text originals allow 1 GiB and 10,000 records per uploader, 2 GiB and
25,000 per case, and 16 GiB and 500,000 per installation. Archived originals
count towards these limits. Keep independent storage and database monitoring
for uploads still in flight, temporary files, and pending object cleanup.
Call `full_clean()` for field validation: `save()` does not run blanket validation.
PostgreSQL constrains required content, relationships, checksums, and numeric bounds.

Normal validation/saves reject changes to case, uploader, creation time, original
text/file/location/person, filename, size, declared content type, checksum, and
submission ID. Changed originals require new records. Source details (including
`source_description`), collection dates and optional type metadata may be
corrected. Saved legacy descriptions remain readable. Revoked collaborators'
evidence/attribution remains; uploader `PROTECT` blocks account deletion while retained.

UUIDs precede save. New instances always insert, never replace matching IDs even
with forced updates; saving deleted instances cannot recreate them.

Model `clean()`/`save()` enforce these safeguards. Queryset/bulk writes, raw SQL,
`FieldFile.save()`/`delete()`, and direct storage writes bypass some/all: treat them
as trusted maintenance, never bulk-ingest/replace originals. This is application
preservation, not storage write protection.

## Private storage and deletion

Django stores files on the filesystem by default. `PANDECT_MEDIA_ROOT` defaults
to `data/media` on the host and `/app/data/media` in Compose, where `app_data`
is mounted at `/app/data`. Installations can instead select
[private Cloudflare R2](operations.md#private-cloudflare-r2-media-storage).
Pandect fetches R2 files through short-lived signed URLs on the server and
continues to authorize downloads, previews, and playback on its own origin.
Generated keys follow
`evidence/cases/<case_id>/<model_name>/<uuid>` without filenames or extensions.
Operators may configure private `STORAGES`. The application supports storage
backends without a filesystem `.path`. See
[coordinated backups](operations.md#database-backup-and-restoration) for the
database and storage requirements.

When downloads are busy, the recovery page links back to the original evidence
and offers a retry of that download after a minute.

Product upload/detail/download/archive/delete recheck current access and parent
case. Private readers also validate the stored key against its record's case and
file namespace before opening it. Attachments use `application/octet-stream`,
`nosniff`, and no-store, returning exact saved UTF-8 for text. Admin omits
storage URLs. Serve public static assets through WhiteNoise and keep media
directories and buckets private.
Exports/jobs must check access themselves; `uploaded_by` is attribution, not
permission, and ORM is a trusted backend boundary.

Trusted ORM deletion removes rows, while ordinary users have no individual path;
superusers use confirmed workflows. Case deletion cascades active/archived evidence.
File apps register `post_delete` through `core.storage.schedule_original_deletion`.
The deletion transaction checks the key and records it with its case, including
for queryset and cascade deletion. After commit, storage cleanup removes the
verified file and closes the pending record. Rollback retains rows and files.

Restore storage access before retrying pending cleanup. The command processes a
bounded number of committed keys and reports how many remain. Run it with the
same default storage configuration used when deleting the records.
Entries without verified case ownership, including pending entries from before
the case field was added, remain pending for operator reconciliation. Confirm
ownership and check for retained database references before removing any file.

```sh
docker compose exec web python manage.py retry_file_cleanup --dry-run
```

After reviewing the counts, retry up to 1,000 committed file deletions.

```sh
docker compose exec web python manage.py retry_file_cleanup --limit 1000
```

If a worker missed the 24-hour deadline for clearing Instagram staging,
check for overdue drafts, failed reviews and interrupted publications. Run the
bounded recovery command until none remain. It rechecks each review under the
case lock and preserves waiting, active and completed publications. A missing
or failed delivery, or one running for at least 45 minutes, counts as interrupted.

```sh
docker compose exec web python manage.py expire_instagram_reviews --dry-run
```

To expire up to 25 overdue reviews and clear their staged files, run the
cleanup without `--dry-run`.

```sh
docker compose exec web python manage.py expire_instagram_reviews --limit 25
```

Failed new evidence or call-audio saves roll back the database before removing
the new file. Callers handle later outer-transaction rollback. Failed metadata
saves and uncertain commits retain files. Upload-side failures can leave
orphans. Keep recovery logs restricted and reconcile files against database
references before removing suspected orphans.

## Migration and backup

Domain apps own evidence tables and `core` owns processing. Follow the
[upgrade procedure](operations.md#upgrades-and-hosted-deployment), including
the paired PostgreSQL and private storage backup.

References: [Django abstract models](https://docs.djangoproject.com/en/6.1/topics/db/models/#abstract-base-classes),
[file storage](https://docs.djangoproject.com/en/6.1/topics/files/), and
[commit callbacks](https://docs.djangoproject.com/en/6.1/topics/db/transactions/#performing-actions-after-commit).
