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
inspect archived originals. Document previews recheck current access and the
same original after the read, even on failure. Call playback checks the
attachment's exact case and parent. Preview and playback requests verify
file size and SHA-256 before parsing.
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
uv run --locked --env-file .env python manage.py test --settings=config.tests.settings document.tests.test_previews document.tests.test_warc audio.tests.test_previews document.tests.test_analysis audio.tests.test_analysis audio.tests.test_m4a core.analysis.tests.test_parser_dispatch --noinput
```

Synthetic fixtures cover revocation, cross-case/foreign attachments, unchanged
downloads, UTF-8 escaping, real PDF rendering, encryption/malformed files, page
limits, recording integrity, and seeking. They do not qualify arbitrary document
fidelity or audio content.

Renderer references: [Python API](https://pypdfium2.readthedocs.io/en/stable/python_api.html),
[package and bundled-library licensing](https://pypdfium2.readthedocs.io/en/stable/readme.html#licensing),
[PyAV installation and bundled FFmpeg](https://pyav.basswood.io/docs/stable/overview/installation.html).
