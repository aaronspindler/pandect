# Investigator interface specification

This guide owns screen behavior. See [DESIGN.md](../DESIGN.md) for shared
visual and accessibility standards, and [validation](validation.md) for checks.

## Navigation and screens

- Cases open to **Case overview**. Keep the overview, **Evidence** and
  **Processing** one action away. Wide screens group the other destinations
  under **Explore**, **Investigate** and **Records**. Compact screens put those
  same links and **Theme** in **Menu** in the top bar. Escape closes the
  open menu and returns focus to its summary. Highlight the current destination.
  **All cases** switches cases and filters accessible names and descriptions by
  ownership. Public and account workflows are covered in
  [marketing](marketing.md) and [cases](cases.md#account-settings).
- In **All cases**, the empty state centers its actions beneath the message.
  **Import case** appears beside **Create case** when case transfer is enabled.
  Case owners start an export from **Case settings**.
  Upload, unlock, inventory review, and progress use dedicated pages, with
  a native file picker, manual status refresh, and a receipt on **Case overview**.
  See [transfer a case](cases.md#transfer-a-case).
- The case header identifies the active case, current role and owner settings.
  **Search this case** sits beside the case name and wraps below it on narrow
  screens. Ctrl/Cmd+K focuses the search field. Two or more characters offer up
  to six quick matches from a bounded sample of local text. Arrow keys and Enter
  select a result. Escape closes suggestions. Quick matches respect exact search
  options and date filters. Typing never sends the query to an external service.
- **Search all results** submits the query with the current filters. Show the
  Cloudflare AI Search destination and **Local only** choice before submission
  when related search is enabled. **Exact matches** and **Related results** load
  independently in the workspace. Without JavaScript the server renders both.
  Distinguish unavailable text, partial counts, incomplete indexing, and a
  completed search with no matches. Keep the source link and attribution on
  each result. Show verified related passages before the case coverage notice.
  **Check indexing status** opens the search section in Processing. See
  [case search](cloudflare-search.md) for coverage.
- **Filter results** narrows both groups by record type or date. Keep **Apply
  filters** beside the exact options, including **Whole words** and **Match
  case**, even when date and type are collapsed. **Clear filters** keeps the
  query and requests exact results locally. Paging exact matches or returning
  from a source stays local. **Continue local search** resumes a large search
  automatically with JavaScript or by link without it. When the source
  inventory changes, offer to refresh stale counts.
- Keep text filters available without external services. Evidence, Images,
  Findings, Repeated identifiers, People, Vehicles, points of interest, the
  case directory and conversation transcripts all filter locally. If a
  collection filter cannot finish within its limits, distinguish the
  unfiltered list from matches and direct the reader to **Search this case**.
- Live collection filters apply after a 300 ms typing pause where supported.
  They update the URL, count, rows, and pagination, starting at page one.
  Group thousands in visible evidence, finding and search counts and page
  ranges. Keep page parameters and numeric data attributes unformatted.
  Filtering in a split Evidence workspace keeps the original open. Distinguish
  an empty collection, no matches, invalid filters, and unavailable search.
  Preserve the criteria and offer a clear or recovery action.
- Evidence and Images provide **Clear filters** for the whole collection form.
  Images returns to the active gallery. In Findings, **Clear search** keeps the
  structured filters and evidence scope. **Clear filters and sort** keeps the
  search and selected evidence. **Clear evidence filter** drops the selected
  evidence and its type while keeping the search and remaining filters. Each
  reset starts on the first page. Findings resets retain timing-only visibility.
- Compatible links keep the shell mounted. Entry to **Processing** uses the
  browser's page navigation. Slow in-place navigation and paging display a
  loading message. Paging updates the affected list or report. Back restores
  the selection, filters, and scroll position. Forward cancels a pending Back
  visit. A trip through **Account** preserves the evidence filter, visibility
  of timing-only or weak findings, Processing history, vehicle imports page
  and writing comparison pages where applicable.
  Short evidence metadata edits, people and vehicle forms, and new Important
  notes use dialogs with full-page fallbacks. Keep the save action in reach
  on tall forms, return focus after closing, and show save feedback beside the
  invoking control. Keep imports, approvals, and deletion on dedicated pages.
- Use short, local copy for the next action, current status, and limits that
  affect the records on screen. Show ranking limits and exclusions where
  they affect the results. Put transfer scope and irreversible consequences beside
  the decision.

Switching between Daily timeline and Recorded chronology preserves the
selected day and display clock. Chronology shows newer days above older ones. Keep date and clock controls
outside the day sections and offer ordinary links when scroll loading is
unavailable. Place each time beside its source, retaining both endpoints of
overnight trips. Both timeline views link to **Unplaced evidence and time
claims**, including on empty days. See [Chronology](chronology.md).

## Visual reference and density

Use [layout and density](../DESIGN.md#layout-and-density) for breakpoints,
row counts and line length. Measure with the actual case header, paging,
mixed records and current fonts. Let long titles and larger text expand rows.
The [earlier workspace studies](design/README.md) record design history.

## Cases and investigative records

Creation asks for a name and explains whether configured external services
can run. **Case settings** leads with **Case details** and **Case access**.
Section links also reach **External services**, **Conversation reporting**,
**Models by task** and **Case data**. Keep advanced model choices collapsed
until requested and reveal the affected controls when validation fails.
Keep the current external services state, destination, and transfer scope
visible. **Models by task** shows the resolved defaults and supported
effort choices. Stack model fields at narrow widths and present indexing
status in Processing.
Follow [cases and collaboration](cases.md) for roles, conflicts and deletion.

People and Vehicles use whole-row links. Open related evidence directly from
a profile and return to the same page. Keep a return from the profile to the
filtered register or local search where available. Group writing actions together. After a Sherlock
decision keep the filter and focus the next undecided candidate when available.
On person and vehicle forms, pair short fields when space permits and give
long fields and the linked error summary full width.
Long single-choice lists in standard fields have a local filter. Typing keeps
the current choice, even when it falls outside the matches. Enter moves focus
to the list. Choosing a record restores all choices. Without JavaScript the
native list remains available. Keep the filter available after updating or
resetting a report in place.
Keep **Delete person** and **Delete vehicle** below **Record details** for owners.
Vehicle headers place **Add a location** and **Import vehicle locations** beside
**Edit vehicle**. See [People](people.md) and [Vehicles](vehicles.md).

## Evidence browsing and reading

- Expand the Evidence total to see counts for every type in the selected state
  (Active, Archived or All), including zero counts. Search, type, person,
  checksum and page do not change that scope. **Filter evidence**
  matches active evidence locally and offers a way back to structured browsing.
- Wide collections show **Evidence**, **Type**, **Details**, and **Date and
  time** columns. In a split or narrow pane, stack details below the title.
  Show explicit person roles, archive labels and matched passages when
  available. Label each time by its role, show its timezone, and preserve
  date-only precision.
- Use real links and expose the selected row with `aria-current`. When a row
  has focus, Up and Down move focus within the page. Enter opens it. The selected
  original takes the page heading, with the collection as a lower-level
  heading. When opening a source from a finding, bring the selected row into
  view once the split layout is ready. A direct link can load the reader styles
  after the list styles. Check the row against the finished pane on a full
  page load as well as a workspace visit. Offer **Show in list** if the record
  falls outside the current page. When the reader hides the collection, offer
  the same action in the reader and open the list at that row.
  Keep search and structured filters in the URL.
  Keep the filter panel, controls and focus outlines inside the pane with or
  without keyword search. In compact layouts keep active criteria and a clear
  action visible with **Filters** closed. **Apply filters** and **Clear filters** keep the
  original, cited position and link to the referring screen.
- Keep a return link in both the split and standalone reader. Use the referring
  screen when present and otherwise **Back to evidence** or **Back to images**.
  Show the title, type, source and time, archive state and **Download original**.
  Offer **Show full title** for a long title that needs more than two lines.
  The unenhanced reader keeps the complete title. **Findings (count)** jumps past the original to
  its complete current findings, including timing-only items. Findings,
  **Analysis history**, and the Evidence list page independently.
- **Info** holds provenance, integrity, saved descriptions and history.
  Keep [dated notes](cases.md#important-items) with the Important controls.
  Announce the result of **Copy checksum** even after in-place navigation.
  Give it a named keyboard focus stop for long content. For active evidence,
  owners and editors can **Edit details**, **Analyze evidence**, and **Mark
  important**. Analyze evidence links directly to identifier and date extraction
  for eligible originals and to **Attribute writing** for text and documents.
  **All analysis methods** opens the compatible
  catalogue. **More** holds secondary actions, including archive or restore.
- Suggest message imports for matching documents. Keep **Other imports**
  available for exports with unexpected names. Selecting a record still
  requires reviewing its contents before publication. On active CSVs, **More**
  also offers [travel manifest review](evidence.md#travel-manifest-csv).
  Show the published review link beside the original for every case member.
  Use native disclosures for source cells and in-page links to step between
  adjacent rows without discarding choices.
- Keep canonical readers and source downloads usable without JavaScript.
  Preview failure leaves metadata and download recovery available. See
  [original previews](original-previews.md) for format and page navigation.
  For a [bank CSV](original-previews.md#supplied-bank-csv), open the masked
  rows first. Keep the source field, return link and held rows reachable by
  keyboard. Offer an explicit way to read the unmasked text.

Archiving keeps the selected reader open with the **Archived** label and
**Restore**, while removing the record from ordinary case work. Evidence
deletion shows the complete paginated inventory and full download before
confirmation. Cancel returns to the same context. See [evidence
retention and deletion](evidence.md#permanent-deletion).

The packet picker can limit the source list to active originals marked
Important. Show marked findings and marked originals separately, with a route
to inspect cited originals. Distinguish checked records from added sources,
keep checks across pages and filters and show off-page choices before adding.
Make **Add selected sources** available above long lists as well as below.
Changing the source list preserves exhibit edits for unchanged records.
Review the current preview before download. Findings, notes and generated
answers stay outside this selection.

From an issued brief, **Reconstruct review** opens a focused private
reader. Keep the issue instant, coverage date and reported event dates
distinct. Leave live suggestions and activity counts out of this reader.
The separate [comparison](evidence.md#reconstruct-a-review) aligns citations
by original, labels each revision when stacked on a phone and links back to
the selected exhibit after checking the source.

## Conversation reading

The **All channels** pair view includes direct Instagram messages in the count,
latest date and transcript. Native Instagram threads remain available. On
phones, keep **Find in chat** and **Jump to date** compact until selected.
Keep a field open when its value or validation error needs attention.

Owners and editors have **Add text message** and an **Import messages**
menu in the Conversations header. The menu offers CSV, HTML, Instagram and
screenshots. Show a wrapping sender and time line above each
selectable message preview. Preserve whitespace and link longer messages to
their full originals. Use the display timezone for date separators and retain
the reported calendar date when an original supplies a date alone.

The [SMS estimator](evidence.md#estimate-sms-cost) is a separate local
tool for owners and editors. Keep the written message beside the final
wording and the segment count. On narrow screens show the current total
above the inputs. Keep all draft fields out of requests. Without scripts
show the limits and manual steps.

In a conversation between two people, give owners and editors **Add voice note**.
Let them confirm the sender and recipient, supply the original audio file, and
leave the sent time blank when unknown. Label each voice note with both reported
participants. Open playback in **Message details** and link to the retained
recording for access to its metadata and download. Keep archived or unavailable
recording status visible.

A real message link opens the named details panel and **View in conversation**
returns to that message and page. Close or Escape returns focus to the message.
When a citation opens a conversation, keep its return link to the original
search or reply visible while the investigator reads the messages.

At the desktop split-view size, **Compare with…** opens a second conversation
from the same case. Give both transcripts a participant heading and a
keyboard-accessible scroll area. The message near the top of the pane being
scrolled sets the reading time. Update the other pane during the scroll and
keep focus in the pane being read. Provide one **Jump to date** control for
dates in either transcript. Jump each pane to its first message on that day and
identify any pane that has no match.
Show the time difference or **Same day** according to the precision of the
original. Narrow screens and high zoom use the single reader.

Show inferred session membership beyond color. Use the first and last cited
messages for boundary labels, even across transcript pages. Show conversation
findings when present and keep their pagination independent. Scroll loading
adds adjacent pages and preserves focus and position when prepending. Use
ordinary GET links for tabs, paging, expansion and recovery, deduplicate date
headings and keep the search terms and highlighted matches when paging. For a
search jump, bring the active highlighted phrase into view and let keyboard focus
continue to the match controls below the message. See
[reading conversations](evidence.md#reading-conversations).

## Evidence creation and batch uploads

Place mixed-file upload beside manual entry and imports on wide screens.
On narrow screens, stack the sections with **Upload files**, **Add a record**
and **Import records** jump links. Open the corresponding section when
following a jump link. Without JavaScript, keep both record sections open.
In single-record forms, lead with original
fields and put **Change type** below the save row. Single-file Document is
the upload fallback.

Show configured limits. Pickers and drop append to the queue without replacing
pending edits. Each row shows filename, title, type, source overrides and state.
Open optional source details after validation errors. Shared details apply to
pending entries until overridden, including with a blank value. **Reset to shared
details** resets all four overrides for one file. Show running totals and
let users isolate failed files. Open saved records in a new tab to preserve
the queue.

| State | Behavior |
| --- | --- |
| Ready | Edit or remove before sending. |
| Uploading or saving | Freeze submitted fields. Show upload progress, then saving until confirmed. |
| Added | Link to the retained record and keep it counted in the batch. |
| Failed | Preserve inputs. A confirmed validation failure permits correction and a fresh submission ID. |
| Outcome unknown | Retry the frozen submission ID and payload to resolve the outcome. |
| Access removed | Stop queued writes and explain recovery. |

**Stop after this file** pauses pending work. **Start another batch** clears the
queue after completion. Explain file reselection if leaving the page or reloading
would drop files. See [intake and duplicate review](evidence.md#investigator-workflow).

Import forms opened from Add evidence return to its import section with the
original evidence filters and selection. Vehicle imports lead with mapping,
duplicates, and rows needing correction.
Completion links to the source CSV and, when observations were retained, to the
map. Message review uses one **Person** chooser per participant, with inline
creation. Call history upload asks for the file, then the source line and export
timezone. Its prepared review compares overlaps, supports individual exceptions,
and flags unresolved times. Show saved choices and pending suggestions across
pages. Applying the remaining unique matches preserves deliberate exceptions.
Confirm the linked and unlinked totals before publishing. For Instagram,
lead with participant decisions, message totals and missing attachments.
For assisted HTML and Instagram imports, allow ten seconds for a manifest
and three minutes for each upload, including its receipt. On timeout, restore
the retry controls. Reuse the submission identity and check staged attachments
again so confirmed files can be skipped.
Limit [Instagram reviews](analysis-communications.md#instagram-message-imports)
and their failures to the account that started them. Other workflows use
case access. For example, another owner or editor can finish a vehicle import.
See the [vehicle](vehicle-location-imports.md),
[message](analysis-communications.md#message-csv-imports), and
[call](evidence.md#call-history-csv-import) workflows.

## Images workspace

Open **Images** from the sidebar or **Menu**. Place search and archive state
above the thumbnails. Show each title and date added. Select a thumbnail or its title to open the image
reader at a real record URL. **Back to images** returns to the filtered page
and the selected thumbnail.

The reader fits the private preview to its viewport. Zoom and use the viewport
scrollbars or arrow keys to pan. **Reset to fit** returns to the initial view.
**Download original** gives access to full detail. Saved image metadata sits
beside the preview when there is room and stacks below it at narrower widths.
The preview, metadata disclosures, and gallery links work without JavaScript.

Owners and editors can choose **Extract messages** from the gallery to select
an ordered set of retained screenshots, or from the reader of an active image
to start with that image. See [screenshot review](analysis-communications.md#message-screenshot-imports).
Choose [**Compare two images**](analysis-extraction.md#comparing-two-images)
from the gallery or from **Analyze evidence** in the reader to review an exact
byte match or possible visual reuse with both originals side by side.

Open [**Saved comparisons**](analysis-extraction.md#review-a-saved-image-pair)
beside the original to find a previous pair. Follow an image title to inspect
the unmarked source. **Back to comparison** and **Back to saved comparisons**
return to the selected region pair and list entry. **Back to images** then
restores the filtered page and thumbnail. Typing a new filter beside an open
list updates its return links. The links also work from the keyboard with
scripts disabled.

## Case overview, Processing, and additional analysis

### Case overview and chat

Keep **Add evidence** prominent for contributors. Offer **Upload files**,
**Add a record** and **Import records** in an empty case, with a direct
external services review for the owner. In an active case put **Latest records**
beside waiting decisions, failures, the current editor’s Instagram imports and
**Review top findings** when visible findings exist. This link opens the
catalogue sorted by value.
**Latest records** interleaves up to three active originals and three saved
findings, newest first, with type and localized time. Retain the source title,
AI attribution and partial coverage on finding rows. Show recent Important
marks with direct links to their sources and notes. Name the cited original
in finding marks, note headings, dialogs and accessible action names. Use
the saved result and item index for Important labels in findings lists.

Keep **Case records** and **Reports** compact. Group available methods by
question. Show unavailable methods below them by setup requirement, linking
owners to the relevant case setting when they can change it. The filterable
**All analysis methods** catalogue uses the same routes and evidence types.
Filter available names and descriptions in the browser. Preserve the
server-side evidence type filter and access to setup guidance without scripts.

In the [Investigation graph](analysis.md#investigation-graph), give each
original a named list of citing findings. Keep surrounding links visible when
a finding is selected. Show the source reader beside the graph on wide screens
and below it on narrow screens. **Back to graph** restores focus to the exact
citation. Closing the preview returns to the finding in the compact graph.
Keep graph controls and selection usable without scripts or color.
Refresh counts and links together. Offer **Show updated results** before
reordering populated branches or interrupting a review. Keep the open group,
scroll position and focused original when it survives. If it disappears,
announce the change and return focus from the removed content to the
current graph tab.

For [graph handoffs](analysis.md#graph-handoffs), keep the review filter,
shared count and held count beside the table. Expose the exact manifest
before saving or downloading. Separate coverage changes from links,
citations and decisions.

Start an available chat with an editable question box and three example questions
for finding passages, ordering events and comparing accounts. Selecting an
example fills the draft. **Review scope** offers all eligible records or only
messages for a wider review. A clarification can prefill the draft and scope.
**Send** submits it. Show case sharing and the configured
processing destination beside the composer. Viewers open saved chats from the
same entry point.

For a new chat, **Choose evidence** opens a paged list of document extractions,
saved sessions and findings. Label AI suggestions at selection and review.
Keep checked items, message ranges and the draft
question across pages. Show the selected versions, gaps and destination before
**Send**. Keep the selection visible on each turn and offer a new chat for a
different selection.

Show the ten most recent chats beside the wide transcript and highlight the
open chat. **All saved chats** opens the paginated list. On narrow screens,
**Saved chats** returns to that list. Opening a saved chat lands on the latest
exchange. Investigator questions appear in right-aligned bubbles with author,
time and source scope. Replies have an open reading column with inline numbered
citations and a **Sources** disclosure for quotations. The individual reply
shows those quotations in full. **Back to conversation** returns to that
exchange on its transcript page.

Keep the follow-up composer below the transcript, using separate transcript
scrolling when space permits. Keep follow-up examples under **Question ideas**.

Only offer **Retry question** on an eligible failed final turn. **Ask again**
restores a previous question to the composer. Wait for an explicit **Send**.
Pending replies show the worker step and available counts. **Review activity**
remains available after completion and full-review replies link to paginated
matches and coverage gaps. Marking a reply saves a link to the whole reply.
See [Evidence chat](analysis.md#evidence-chat) and [Important
items](cases.md#important-items).

### Processing and refresh

**Browse findings**, **Analyze evidence**, and **Run checks again** are direct
header actions, with setup and reprocessing limited to owners and editors.
Five links immediately below the header show **Needs review**,
**Waiting**, **Processing**, **Finished**, and **Failed** totals and jump to
full-width sections. Include private Instagram work only for the requester.
Order current reviews and actionable failures ahead of active and finished
work. Reveal empty sections when targeted. A trip address check links back
to its observation and shows why an
estimate is flagged or missing. **Mark reviewed** acknowledges an exception and
leaves the map state visible. Processing shows
running stages and available progress. Finished links to recent results and
completed work history, including partial and unsupported checks. Failed leads to current failures, available recovery,
and retained failed attempts. **View search indexing progress** retains focus
and disclosure state when its stage and counts update.

Load **History** only when requested by a link, filter, page or batch.
Group individual checks with preparation, imports, trips, daily conversation
reports, earlier chat failures and saved analysis counts. Individual checks have
evidence-type and status filters, with finished checks selected by default.
Completed and failed history scopes cover the corresponding checks, preparation,
imports, trips, and daily reports. Batch and check links preserve applicable
history filters. **Recently prepared work** lists batches that finished
preparing their checks. **Checks queued** describes completed preparation. See [worker
progress](background-tasks.md#investigator-progress-and-completed-imports).

Update progress and the case badge in place while the tab is visible. Fall back
from the event stream to status checks every 30 seconds while idle and five
seconds during active work. A visible pending chat checks every second with
backoff if the stream is unavailable. **Refresh status** serves the manual path,
including without JavaScript. Updates time out after 15 seconds. After three
consecutive failures, **Retry updates** resumes them. Returning to a paused
tab still checks case access and role.

Keep populated or filtered lists, selected originals, open forms and maps in
place. Use **Show updated results** in case collections and named refresh
links for findings and history, including histories populated only by call
imports. Keep a requested refresh pending through a failed status check so a
successful retry can apply it. The first unfiltered People or Vehicles record
can appear automatically if the empty collection is unused. A form or focus
inside the list defers that update. Access loss stops updates, clears private
contents, and offers **All cases**.

### Methods, findings and reports

Method setup carries the selected original and Evidence return context through
source selection, validation, cancellation and Processing. Analysis source
search, paging and removal update the picker without replacing task fields or
open options. Show local matches and additional related sources separately.
Provide a link to inspect the matching material before choosing a source.
Keep sample assignments and grouping choices beside their sources.
Identify unavailable selections without disclosing their content and require
removal before starting. When a draft edit interrupts picker navigation, announce the
interruption and leave the picker controls available to retry. Focus the error
summary if a report filter is invalid. Keep required evidence and questions
visible and put tuning under **Options**. Explain unavailable sources beside
their selection and link
preparation where applicable. All actions have ordinary form fallbacks.

[Reference checks](analysis-extraction.md#check-email-references) link the
literal header, report page or inventory row and return to the gap. Keep
IPED assignments beside their originals, require inventory confirmation
and offer a fresh email selection from a focused gap or a complete result.

Use explicit quotation selection for **Compare a claim**. **Compare plans with
locations** initially checks an eligible focused source and respects later
changes. It uses separate statement and observation pickers, quotes in context,
and reviews the interpreted subject, place and time before queuing. Comparison
results link the exact passage, observation or saved trip membership. Sighting
groups show the anchor, individual connections, supporting and contrary sources,
and saved reviews. See [plan and location
comparisons](analysis-locations.md#compare-plans-with-locations) and
[source-linked analysis](analysis.md).

- Lead run overviews with findings and citations. Show incomplete coverage in
  **Coverage and notes** and expand the run notes when warnings specific to the
  run remain.
  Put selected sources, settings, history, downloads and **Run again** in the
  supporting disclosure. Preserve the destination and versioned source scope.
- In **Browse all findings**, follow the Evidence layout with a toolbar above
  the full-width results. Keep available search, Method, Evidence type, Person, Result
  history and **Apply filters** visible together on desktop.
  In a narrow workspace, group the selectors under **Filters and sort**.
  Expand them when a structured filter is applied or the form has errors.
  A sort alone shows **Applied** and leaves the menu closed so the findings
  or the link to Processing remain visible.
- Show **View cited evidence** on each catalogue finding with available
  sources. Open the exact finding at **Cited evidence**, with a Back
  link that restores the search, filters and page. Offer the conversation or
  trip shortcut in the row when it has a single eligible citation.
- Individual findings use one reading column with **View cited evidence** near
  the title. Put quotation, original source link and provenance together. Offer
  **View in conversation** beside messages with a direct conversation and
  **View trip** beside vehicle observations with saved trip membership. Show
  **AI suggestion** beside generated output. Keep coverage, review status,
  important warnings and failure reasons visible.
- Put offsets, native IDs and other secondary values under **Finding details**.
  Render relevant regions, recording intervals, paired passages and
  observations using their retained anchors. Show structured values when
  they form the result.
- Hide timing-only message pairs by default in run, catalogue, person,
  conversation and case highlight views. Show the hidden count and
  **Show all findings**. Preserve the reveal setting and direct finding URLs.
- Reports show totals, scope and warnings before records. Section links jump to totals, participant pairs and records when present. Filters update
  results in place and preserve the selection in the URL. Direct original links
  from findings and reports return to the same row, filters and page. Disclose methods under
  **About this report**. Totals cover the full filtered scope. Paginate grouped
  and long structured lists independently and keep complete downloads available.

### Trips and maps

**Trips** keeps **Vehicle** and **Jump to date** visible above the trip map and
history. A date jump previews the first overlapping trip in the displayed
timezone. If there are no matches, the investigator can preview another trip
from the retained history. Show the selected trip’s source-linked endpoints
beside the map on wide screens and above it on narrow screens. Use a full-width
comparison table for history, with labeled, stacked rows on phones. Trip
history, coverage gaps and POIs paginate separately.

**By day** pairs a stationary map with a chronological list for one local date.
Match each trip’s number and color on both surfaces. Keep the current map area
while the reader changes dates or filters, provide **Only this trip** for shared
routes and **Fit selected trips** to bring the selection into view. On small
screens pin the map above the list only when the reader still has room to use
both. See
[Trips and the investigation map](maps.md).

## Collaboration and request behavior

[Follow-ups](cases.md#follow-ups) under Case records show the assignee, due
date and current state. Keep the initial citations separate from proposed
completion evidence. Return focus to the cited row and preserve earlier
resolutions on reopening. Show unsaved changes separately from the current
assignment if a colleague updates it during review. Earlier resolutions
are read-only. Viewers can inspect sources and history.
Only show resolution controls for an active assignment.

Invitation and membership screens name the person, role, state, and recovery
action. Keep acceptance after verification and show account-switching recovery
when the email differs. Save role changes explicitly and confirm removals by name.
See [cases](cases.md#invitations).

[Case digests](cases.md#weekly-case-digests) keep the owner's offer separate
from the recipient's choice. Show the period, cutoff and delivery time above
source links. Distinguish skipped entries, current source availability, pending
case work and delivery recovery. Place reviewed brief links after the changes.

Private requests require current server-side access. Inaccessible objects use
generic not-found responses. Prohibited writes use permission-denied responses.
Enhanced uploads distinguish access errors from successful JSON, and reuse
normal validation and idempotent submission rules.

## Accessibility and acceptance

Follow the [design review](../DESIGN.md#completion-and-design-review) and
[interface review coverage](interface-review.md). Use synthetic records for
visual and browser checks.
