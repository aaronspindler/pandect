# Original image, document, and recording previews

The Evidence reader offers private local previews of supported originals and
call recordings. Previews need no analysis run or inference credentials.

**Download original** opens the stored file without recomputing its checksum.
It returns an unavailable page if storage cannot open the file. When a preview
reports an integrity problem, ask the administrator to check the retained
original and storage before relying on a downloaded copy.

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

## Documents

UTF-8 documents display escaped read-only text, preserving decoded characters,
whitespace, and line endings. The reader discloses when it omits an initial BOM.
It displays HTML-like text literally. Downloads serve the available stored bytes.

A `.eml` Document shows decoded headers and body text. The preview prefers the
plain-text body and extracts literal text from an HTML-only body. The reader
escapes the result and excludes attachment contents, links embedded as
attributes and remote content. **Skipped email parts** lists omissions and
**Raw email headers** shows selected claims, including repeated values.
Both work without JavaScript. **Download original** preserves the entire email file.
See [email extraction](analysis-extraction.md#email-extraction) for coverage.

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
Changing pages clears the selection. **Back to statement** returns to the
value in the saved extraction. A missing or mismatched reference leaves the
page unmarked.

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
Responses use private/no-store and `nosniff` and omit storage paths.
The Linux release image requires Landlock ABI 3 or later (Linux 6.2 or newer
with Landlock enabled) and libseccomp for file decoding. The child can read
its parser and runtime files and write to its own scratch directory. The
policy blocks other file access, socket creation, and cross-process access.
An unavailable sandbox makes previews and decoding operations fail closed.
Host-native Linux deployments can require the same policy by setting
`PANDECT_REQUIRE_PARSER_SANDBOX=true` with libseccomp and Landlock enabled.
Image, document, and recording previews share two read and decode slots per web
process. Each account and case can use one active slot and have up to four
requests waiting. Requests can wait up to five seconds. If the preview queue is
busy, try again shortly or download the authorized original.

Run focused PostgreSQL integration/parser checks:

```sh
uv run --locked --env-file .env python manage.py test --settings=config.tests.settings document.tests.test_previews audio.tests.test_previews document.tests.test_analysis audio.tests.test_analysis audio.tests.test_m4a core.analysis.tests.test_parser_dispatch --noinput
```

Synthetic fixtures cover revocation, cross-case/foreign attachments, unchanged
downloads, UTF-8 escaping, real PDF rendering, encryption/malformed files, page
limits, recording integrity, and seeking. They do not qualify arbitrary document
fidelity or audio content.

Renderer references: [Python API](https://pypdfium2.readthedocs.io/en/stable/python_api.html),
[package and bundled-library licensing](https://pypdfium2.readthedocs.io/en/stable/readme.html#licensing),
[PyAV installation and bundled FFmpeg](https://pyav.basswood.io/docs/stable/overview/installation.html).
