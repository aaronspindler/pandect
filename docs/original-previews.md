# Original image, document, and recording previews

The Evidence reader offers private local previews of supported originals and
call recordings. Previews need no analysis run or inference credentials.

**Download original** opens the stored file without recomputing its checksum.
It returns an unavailable page if storage cannot open the file. When a preview
reports an integrity problem, ask the administrator to check the retained
original and storage before relying on a downloaded copy.

If an original has no preview, a supplier’s [DROID format report](analysis-extraction.md#check-file-formats-against-droid)
can help distinguish an unsupported format from an uncertain identification.

## Images

Open **Images** from the case sidebar or **Menu** to browse the private
image gallery. Photos and stickers imported from conversation HTML appear here
as image evidence. Their readers link to the messages that carried them.
[Instagram imports](analysis-communications.md#instagram-message-imports)
also retain supplied photos as image evidence.
Select a title or thumbnail to inspect the image. The Evidence reader offers
the same zoom, pan and fit controls as the gallery reader. **Back to images** keeps the
gallery filters, page, and selected thumbnail. The parser supports
JPEG and single-frame PNG up to 16 MiB and 50 million pixels, including 48 MP
iPhone RAW exports saved as JPEG within those limits. For multi-picture JPEGs
it previews the primary image. The original retains the other pictures.

If the current metadata check found an unsupported file format for these
exact bytes, the reader offers **Download the original** in place of the
preview, including without JavaScript. A filename or declared media type
alone cannot rule out a preview. See the [HEIC still trial](analysis-extraction.md#heic-still-trial)
for the difference between preserving a photo and reading its clock.

The parser applies EXIF orientation, flattens transparency onto white, and
encodes a JPEG preview up to 2,048 pixels on its longest side, without source
metadata. Use **Zoom in** and **Zoom out** to inspect the preview, and scroll
or use arrow keys in the image area to pan. **Reset to fit** returns the view
to its initial size. **Download original** preserves access to full detail.

Current case members can inspect previews and saved
[image metadata](analysis-extraction.md#reviewing-image-metadata-and-ocr),
including for archived images. The preview, metadata, and original download
are available with JavaScript disabled. JavaScript adds the viewer controls,
loading state, and a message for unsupported, corrupt, oversized, missing, or
changed files. A retained crop or marked region can appear beside its finding
for comparison.

On an active image, **More → Check assignments** opens a
[comparison of scheduled and reported assignments](chronology.md#check-assignments-at-an-image-event)
at a time the investigator confirms against the image.

## Documents

UTF-8 documents display escaped read-only text, preserving decoded characters,
whitespace, and line endings. The reader discloses when it omits an initial BOM.
It displays HTML-like text literally. Downloads serve the available stored bytes.

A `.eml` Document shows decoded headers and body text. The preview prefers the
plain-text body and extracts literal text from an HTML-only body. The reader
escapes the result and excludes attachment contents, links embedded as
attributes and remote content. **Skipped email parts** lists omissions and
**Raw email headers** shows selected claims, including repeated values.
Both work without JavaScript. Links from an
[attachment comparison](analysis-extraction.md#find-a-file-in-email-attachments)
open the cited entry without decoding the message body. Choose **Read email text**
for the normal preview. The inventory stays available even when the body
exceeds the text limit. Direction controls appear as visible escapes.
**Download original** preserves the entire email file.
See [email extraction](analysis-extraction.md#email-extraction) for coverage.

A link from [Compare flight itineraries](analysis-extraction.md#compare-flight-itineraries)
reopens the checked email and highlights the decoded field line or Date
header. Where supplied, the matching JSON-LD path and literal value appear
separately. **Back to itineraries** returns to that field. If the field is
unavailable, compare the original before relying on the saved report.

[Email reference checks](analysis-extraction.md#check-email-references)
open the cited raw header, even if the full body exceeds the reading limit.
The original preview also lists In-Reply-To and References when supplied.
[Exhibit checks](analysis-extraction.md#check-report-exhibits) open the cited
PDF page or highlight the original CSV row as text. Return to the comparison
or focused finding to inspect the other sources.

PDFs render local page images with Previous/Next navigation and a **Page number**
field with **Go to page**, including without JavaScript. Page changes retain the
evidence-list filters. On unmarked pages, use **Zoom in**, **Zoom out** and
**Reset to fit** as in the image reader. Scroll or use the arrow keys in the
zoomed page to pan. The original download and marked statement regions stay
available independently. Invalid page requests offer **Open first page**. PDFium
renders in the isolated parser. The reader displays the rendered page image.
Preview images stay local and are generated per request.

Links from [statement rows](analysis-extraction.md#native-pdf-statement-rows)
mark the selected text on the original page. The reader checks the saved
extraction, current document checksum and page before drawing the outline.
Changing pages clears the selection. **Back to statement** or **Back to app
orders** returns to the value in the saved extraction. A missing or mismatched
reference leaves the page unmarked.

Document previews allow up to 16 MiB per original, 2 MiB decoded text and
100 PDF pages. Each PDF image request renders one page at up to 2,048 pixels
per side. See [parser bounds](analysis-extraction.md#resource-and-privacy-bounds).
Encrypted or malformed PDFs, invalid pages and exhausted limits offer
**Download original**. Missing files or integrity failures ask for an
administrator's storage check.

### Calendar invitations

Open a retained UTF-8 `.ics` Document. **Supplied versions** groups events by
the exact invitation ID (`UID`) and orders them by `SEQUENCE`, starting at zero
when omitted. Use **Fields and source lines** to inspect the organizer, location,
start, exclusive end, status and participant responses. A line link reopens the
original property, including continuation lines. The component link opens its
`BEGIN:VEVENT` line. Use **Back to version** to return. A scheduled time or a
reply cannot establish identity or attendance.

Choose **From date** and **Through date** and select **Show starts** for up
to 93 days, inclusive, on each source's clock. For a moved meeting, either
the new date or the [original start](https://datatracker.ietf.org/doc/html/rfc5545#section-3.8.4.4)
finds the change. Follow the two line links to check both values. An individual
cancellation remains visible at the original start. A whole-series cancellation
stays in the version history and supplies no starts. This view compares starts,
so an event already in progress can fall outside the range.

- The preview uses the highest supplied sequence for each series and each
  changed instance. [Participant replies](https://datatracker.ietf.org/doc/html/rfc5546#section-3.2.3)
  stay separate, even when a reply has an unreadable date. The reader checks
  changed instances against the series before filtering dates. Duplicates
  keep their own source lines and count
  once. Different claims at the highest sequence, inconsistent organizers
  and unresolved changes withhold the affected series. File order never
  settles a tie. An export can omit later messages.
- All-day dates stay dates. A time without a zone stays on its supplied
  clock. Named zones use installed rules, which may differ from the sender's
  or change after an update. Embedded zone definitions stay in the source.
  For a repeated local time the first offset applies. A nonexistent supplied
  time withholds starts. A [recurring start](https://datatracker.ietf.org/doc/html/rfc5545#section-3.3.10)
  in a daylight-saving gap is skipped without consuming an occurrence.
- The local parser supports Gregorian iCalendar 2.0 event components,
  including consecutive calendars. It handles daily and weekly repeats,
  intervals, weekly weekdays starting the week on Monday, a count or an
  inclusive end, and explicit additions and exclusions on the same clock.
  Monthly rules, time ranges in additions, changes to all subsequent
  instances and unavailable zones stay for manual review.
- Review is limited to 128 KiB of decoded text, 2,048 lines, 4,096 characters
  per folded property, four nesting levels and 64 event components. Counting
  earlier starts is limited to 3,660 days. A series that would exceed the
  256-start display limit is withheld. Shorten the date range or check the
  source. A malformed structure falls back to the ordinary UTF-8 reader.

The isolated preview reads one verified original. It never responds to an
invitation, follows a link, opens an attachment, runs an alarm or contacts a
calendar provider. The date range stays in the reader URL. Reopening recomputes
the preview without publishing occurrences, joining people or adding chronology
records. [Document intake](evidence.md#investigator-workflow) and any configured
processing of extracted text remain separate.
### Supplied bank CSV

For an offline review, have the owner [turn off external services](cases.md#external-ai-and-hosted-search)
**before upload** or use [air-gap mode](operations.md#air-gap-mode). The
preview runs locally. Ordinary upload checks still extract the complete text.
The original, saved extraction and any enabled search or model workflows can
contain full account numbers. Turning services off cannot recall a transfer.

Open an authorized `.csv` **Document**. **Bank activity** appears for this
exact first line, in order, with no quotes or spaces around the headings.

```csv
Account,Authorized,Posted,Reference,Description,Kind,Amount,Currency
```

- Select a value, including **Blank**, to outline its field in **Source rows**.
  Each link identifies the original SHA-256 and one-based physical row and
  column. Row 1 is the header. **Back to row** returns to the interpretation.
  **Show unmasked text** displays the decoded original. **Download original**
  preserves the bytes, including any UTF-8 byte-order mark. Treat formulas as
  untrusted text when opening a downloaded file elsewhere.
- The **held for review** count jumps to the first uncertain row. Compare
  linked entries against the source. Use **Matching exports** to check other
  active documents in this case with the same checksum. Different files
  need separate review. No row is merged, summed or posted to a ledger.
- The preview masks the account column except for the last four digits of a
  supported number. It also obscures long numeric strings in free text. Other
  identifying details can remain. A matching suffix does not link accounts.
  [Mark the original Important](cases.md#important-items) and cite the row,
  column and reference in a dated note to record a decision.

The [format and comparison rules](analysis-extraction.md#bank-csv-review)
describe the accepted values. Other headers open as ordinary unmasked text.
A recognized header with no data shows an empty result. A broken row,
multiline value or exceeded limit withholds the table. Inspect the unmasked
text or obtain a complete export. Keep the earlier original.

### Inspect a WARC response

Add an authorized public capture as a **Document** (`.warc` or `.warc.gz`).
A single response or revisit opens directly. With several, choose a **WARC
record** and **Open record**. Positions count every record from one, including
requests. A response can report a missing resource (404 or 410). A capture
with only requests cannot answer what the server returned. Choose another
record if the selected HTTP headers are unreadable. If the archive framing
fails, ask for a complete export and retain both originals.

- Check **Captured** against **Imported**. Capture time uses your display
  timezone, falling back to the recorded UTC time if conversion falls outside
  years 1–9999. **HTTP Date** and **HTTP Last-Modified** are server claims.
  None establishes when someone first published or saw the page. The preview
  shows the selected status, safe HTTP(S) hostname, recognized dates and media
  type, length and integrity details.
  The reader never visits the site, follows redirects or renders the body.
- Open **Record reference and checksums**. Cite the case document, verified
  original SHA-256, record number and byte range, capture timestamp and UUID
  if available. For gzip include the compressed member number and file range.
  The record range is relative to that expanded member. Byte ranges start at
  zero and exclude the end. Positions distinguish even repeated IDs.
- Check the WARC block (HTTP headers and body) separately from the recorded
  payload. Pandect compares supplied SHA-256 or SHA-1 in Base32 or hex.
  A match checks those bytes against the supplied value. It cannot authenticate
  the capture. Investigate mismatches before relying on it. A revisit can omit
  the earlier body. The reader never retrieves it or verifies a missing,
  partial, segmented or transfer-encoded payload.

This is an offline subset of [WARC 1.1](https://iipc.github.io/warc-specifications/specifications/warc-format/warc-1.1/)
and 1.0. Supply complete CRLF-framed records and headers, UTC timestamps and
`application/http` responses. The limits are 16 MiB each for input and total
expanded bytes, 32 KiB per header section, 100 records and 100 gzip members.
Members must contain whole records. Paths in member names are rejected.
[WACZ packages](https://specs.webrecorder.net/wacz/1.1.1/) stay closed.
The reader cannot validate their manifests, indexes and referenced bytes.

**Coverage decision.** In a synthetic Ontario ferry notice on 2 January 2025,
a screenshot lacked the status and resource date. Two records shared a capture
time. The first reported 404 and the second 200 with a Last-Modified claim of
31 December 2024 at 21:00 GMT. A requests-only export had no answer and a
truncated capture could not verify the complete payload. Use this reader for
that narrow question. Coverage ends with the supplied records. There is no
collector, lookup fee, API key or provider quota. Allow for private storage,
local parsing and support for rejected exports. No preview copy is saved.
Before intake check collection, case access, storage, attribution and reuse
rights for the **whole file**, including cookies, credentials and unrelated
records. The original download includes all of them. See [upload
privacy](evidence.md#investigator-workflow) and [text extraction](analysis-extraction.md#web-archives).
### Review a supplied Assemblyline report

To check which retained document a report describes, add the supplied `.json`
and the original as separate Documents. Only use material the case may retain
and share with its members. Open the report and choose **Review Assemblyline
report**. The link appears on active text previews containing `"api_response"`.
Search by title or filename, then select another active document in this case.
Viewers can inspect the pair. **Choose another document** keeps the search.
Open either source and use **Back to report check** to repeat the comparison.

Pandect verifies both stored lengths and SHA-256 checksums on each read. The
only candidate is `/api_response/files/0/sha256`, a lowercase SHA-256 for exactly
one submitted file. A different root, missing digest, multiple submissions or
conflicting root references withhold the comparison. A matching child, filename
or service key cannot substitute. A match establishes neither the report's
authenticity nor compromise. Check the report's claimed file size, submission
ID, submitted and completed times, and each result's creation time against the
originals and their separate collection dates. Missing values stay visible.

- **Reported files** follows digest keys and children in the supplied tree.
  **Service observations** keeps each result or error separate, including
  contradictory titles. Expand references for JSON pointers and relative paths.
  An extracted output links to a file only along its reported parent edge.
  Conflicting child metadata leaves that branch unlinked. Missing metadata
  is flagged separately. Supplementary outputs are separate references.
  Neither creates evidence.
- **Coverage gaps** includes incomplete branches, duplicates, cycles, missing
  records, uncertain service identity, partial results and errors. Counts cover
  attributable records shown. Selection and exclusion can name categories.
  Filters can remove records. A missing result cannot prove a service ran,
  skipped a file or found nothing. Check the retained JSON for full details.
  The comparison omits section bodies, scores, diagnostics and embedded links.

#### Supported export and limits

This pilot reads a sanitized UTF-8 [full submission response](https://github.com/CybercentreCanada/assemblyline-ui/blob/83bc8dc9d2abd81a5d79d83e6efcd1249ecd03fe/assemblyline_ui/api/v4/submission.py#L372-L414)
in the successful [API envelope](https://github.com/CybercentreCanada/assemblyline-ui/blob/83bc8dc9d2abd81a5d79d83e6efcd1249ecd03fe/assemblyline_ui/api/base.py#L289-L307)
with [v4 server version](https://github.com/CybercentreCanada/assemblyline-base/blob/4fe9c3fa982a4423d0187fe05c78e992fccf878c/assemblyline/common/version.py),
status 200 and empty error message. Keep the [submitted files and times](https://github.com/CybercentreCanada/assemblyline-base/blob/4fe9c3fa982a4423d0187fe05c78e992fccf878c/assemblyline/odm/models/submission.py#L137-L155),
[digest tree](https://github.com/CybercentreCanada/assemblyline-base/blob/4fe9c3fa982a4423d0187fe05c78e992fccf878c/assemblyline/datastore/helper.py#L590-L642),
and the [full response's keyed records](https://github.com/CybercentreCanada/assemblyline-ui/blob/83bc8dc9d2abd81a5d79d83e6efcd1249ecd03fe/assemblyline_ui/api/v4/submission.py#L446-L468)
for [results](https://github.com/CybercentreCanada/assemblyline-base/blob/4fe9c3fa982a4423d0187fe05c78e992fccf878c/assemblyline/odm/models/result.py#L112-L168)
and [errors](https://github.com/CybercentreCanada/assemblyline-base/blob/4fe9c3fa982a4423d0187fe05c78e992fccf878c/assemblyline/odm/models/error.py#L20-L47).
Preserve keys, corresponding file hashes, service names and versions when
redacting. A list of result keys alone is insufficient. The report reflects
the exporter’s access and [filtering](https://github.com/CybercentreCanada/assemblyline-ui/blob/83bc8dc9d2abd81a5d79d83e6efcd1249ecd03fe/assemblyline_ui/helper/result.py#L109-L124)
at export time. No refresh or cross-installation coverage is implied.

Allow 1 MiB for the report and 16 MiB for the original, with a shared
three-second storage budget. The isolated reader allows 20 seconds wall time,
15 CPU seconds, 24 levels and 12,000 JSON values including ignored content.
It rejects repeated JSON keys and unknown formats. Other limits are 100 tree
files, 100 entries per inspected list or service map, 512 characters per label,
500 titles and output references combined and 250 parser warnings. Busy or
unavailable readers can be retried. For changed evidence, reopen the sources
and check integrity. For oversize or unsupported input, inspect the original
manually. The comparison allows 10 requests per user and 30 per case per minute.

This is a transient preview. It saves no association or analysis and runs no
reported file. It works with local storage offline and uses no Assemblyline
installation, lookup, model, API quota or provider storage. Normal evidence
retention and optional [request history](request-activity.md) still apply.

#### Pilot decision

Proceed with this read-only format for checking the submitted root and finding
coverage gaps. In eight generated pairs, a scripted field-by-field check from
the text reader and the comparison each made zero root errors. Looking for a
checksum anywhere in the JSON gave three false matches. Median time from an
open report to the decision was 192 versus 138 ms in Chromium and 204 versus
160 ms in WebKit. These measure local navigation and scripted extraction.
A separate AI reading exercise on six raw and six rendered examples made no
root or output-count errors in either group. It provides no human timing
evidence. Recheck the pinned export shape against authorized deployment
samples and measure investigator performance before expanding support.
Defer automatic imports, other formats and live retrieval. Maintaining the
reader requires checking changes to the envelope, filtering and service keys.

## Recordings

Audio evidence and call recordings offer native playback without prior analysis.
The call reader shows ten additions per page and previews long transcripts.
**Info** shows checksums and attachment-record downloads for the current
recordings and transcripts page.
Open a recording's audio preview to validate and play that recording. Attachment
citations open the cited addition directly, including audio intervals.

### Review a recording

The Audio evidence reader and the selected Call or FaceTime recording offer a
seekable waveform when local timeline preparation is available. Use the player
to change speed, move back or forward by ten seconds, or jump from a timestamp in the
transcript, **Key moments**, or **Audio markers**. A conversation voice note
links to its Audio evidence reader for these tools.

**Follow transcript** highlights the current saved passage and keeps it in view.
Scroll to read elsewhere while the highlight continues updating, then use
**Resume follow** to return to the current passage. Select a saved version to
review its timing and suggestions together. With two or more versions, owners
and editors can [compare the saved wording](analysis-extraction.md#compare-recordings-and-transcripts)
and replay a disputed passage. The reader labels coarse timing and unresolved
passages. Supplied transcripts remain readable alongside the recording.

**Key moments** shows AI suggestions such as a claim, commitment, or correction,
with links to the supporting recorded passages. Suggestions come from the
claims and commitments check for the selected transcript version. Normal intake
can queue that check when the transcription and text destinations are configured
and external services are enabled. Saved suggestions stay readable with services off.

**Audio markers** shows local signal measurements, including near-silent ranges
and changes in peak level. With **Skip quiet sections** enabled, the player steps
over sustained near-silence on the original time scale. The control starts off.
Use **Play skipped section** to hear the interval again. The player allows
one millisecond of seek rounding at the start of a replay. Explicit seeks and citations
take priority over automatic skipping. A faint sound may fall below the
measurement threshold, so leave skipping off when listening for low-level detail.

An owner or editor can choose **Prepare recording timeline** to queue a local
waveform and signal-marker check. It streams the verified original through the
isolated parser, including supported recordings that exceed the size or duration
limits of the full audio metadata check. Matching queued work is reused, and
older saved measurements stay available. The waveform covers the whole recording
and the saved marker lists have a fixed maximum size. The reader flags changed
or missing originals. Returning to the recording restores the saved waveform
with quiet skipping off. Preparing a timeline alone does not establish readiness
for full audio inspection. The analysis picker checks the stored byte size.
When a saved timeline includes decoded measurements, the picker also flags
recordings that exceed the full inspection duration or decoded size limit.

### Playback and recording formats

Playback supports uncompressed signed 16-bit little-endian PCM WAV or AAC in
M4A with one audio stream and no video. Both support mono or stereo at 8–48 kHz.
The original streams to the browser without a playback-specific file size or
duration limit. The browser decodes it. If it cannot play the recording, the
original is available to download.

Seeking supports one HTTP byte range, including open-ended/suffix ranges.
Invalid or multiple ranges return `416`. Every request rechecks current case
access, the evidence or attachment, the private storage key, expected size,
checksum and storage version. A new version requires reading and verifying
the entire original against its SHA-256 before the isolated parser checks
format and duration. Each web process can reuse four verified recordings for
up to five minutes. A different process or expired entry repeats verification.

For local files, only parser metadata is reused. Pandect opens the original
and checks the device, inode, size and nanosecond modification and change
times. A change during a read stops the stream. For R2, Pandect checks the
object tag, modification time, size and any version ID before reuse. It keeps
a read-only handle to the unlinked, verified temporary file for objects up to
64 MiB. Larger objects or missing version metadata require full verification
per request. Up to four remote streams can be active per process. Concurrent
listeners read independent byte ranges. Expired handles close on the next
cache lookup or process exit. No recording becomes a public URL.

### Which recordings can I review?

| Task | Limits for a supported recording |
| --- | --- |
| Listen or prepare a local timeline | Up to the [retained file limit](evidence.md#investigator-workflow). No separate duration limit. Playback also depends on browser support. |
| Run the full audio metadata check | Up to 16 MiB each for the original and decoded PCM, and up to 30 minutes. |
| Request [transcription](analysis-extraction.md#transcription-and-audio-measurements) | Up to 64 MiB of original data and 45 minutes, subject to the decoded audio limit. Requires the configured external service. |

All three workflows preserve the original time scale. A long recording can
play even if the full metadata check cannot run. Each transcription run
decodes a selected recording once and sends authorized chunks of at most 30
seconds. M4A decoding uses PyAV with bundled FFmpeg libraries and requires
continuous timestamps from zero.

## Privacy and validation

Every route requires a verified, currently authorized case member. Viewers may
inspect archived originals. Call playback checks the attachment's exact case and
parent. Preview and playback requests verify file size and SHA-256 before parsing.
Image and document previews recheck the verified account, current case access
and original identity after the queue wait and before returning, including
on error.
Responses use private/no-store and `nosniff` and omit storage paths.
The Linux release image requires Landlock ABI 3 or later (Linux 6.2 or newer
with Landlock enabled) and libseccomp for file decoding. The child can read
its parser and runtime files and write to its own scratch directory. The
policy blocks other file access, socket creation, and cross-process access.
An unavailable sandbox makes previews and decoding operations fail closed.
Host-native Linux deployments can require the same policy by setting
`PANDECT_REQUIRE_PARSER_SANDBOX=true` with libseccomp and Landlock enabled.
Image, document and recording previews and [app order
verification](analysis-extraction.md#app-order-history) share two read and
decode slots per web process. Each account and case can use one active slot and have up to four
requests waiting. Requests can wait up to five seconds. If the preview queue is
busy, try again shortly or download the authorized original.

Run focused PostgreSQL integration/parser checks:

```sh
uv run --locked --env-file .env python manage.py test --settings=config.tests.settings document.tests.test_previews document.tests.test_warc audio.tests.test_previews document.tests.test_analysis audio.tests.test_analysis audio.tests.test_m4a core.analysis.tests.test_parser_dispatch --noinput
```

Synthetic fixtures cover revocation, cross-case/foreign attachments, unchanged
downloads, UTF-8 escaping, real PDF rendering, encryption/malformed files, page
limits, recording integrity, and seeking. They do not qualify arbitrary document
fidelity or audio content.

Renderer references: [Python API](https://pypdfium2.readthedocs.io/en/stable/python_api.html),
[package and bundled-library licensing](https://pypdfium2.readthedocs.io/en/stable/readme.html#licensing),
[PyAV installation and bundled FFmpeg](https://pyav.basswood.io/docs/stable/overview/installation.html).
