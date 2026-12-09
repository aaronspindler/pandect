# Original image, document, and recording previews

The Evidence reader offers private local previews of supported originals and
call recordings. Previews need no analysis run or inference credentials.

**Download original** opens the stored file without recomputing its checksum.
It returns an unavailable page if storage cannot open the file. When a preview
reports an integrity problem, ask the administrator to check the retained
original and storage before relying on a downloaded copy.

## Images

Open **Images** from the case sidebar or **Case Tools** to browse the private
image gallery. Photos and stickers imported from conversation HTML appear here
as image evidence. Their readers link to the messages that carried them.
Select a title or thumbnail to inspect the image. **Back to images** keeps the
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
escapes the result and excludes attachments, links embedded as attributes,
and remote content. **Download original** preserves the entire email file.
See [email extraction](analysis-extraction.md#email-extraction) for coverage.

PDFs render local page images with Previous/Next navigation and a **Page number**
field with **Go to page**, including without JavaScript. Page changes retain the
evidence-list filters. Invalid page requests offer **Open first page**. PDFium
renders in the isolated parser. The reader displays the rendered page image.
Preview images stay local and are generated per request.

Document previews allow up to 16 MiB per original, 2 MiB decoded text and
100 PDF pages. Each PDF image request renders one page at up to 2,048 pixels
per side. See [parser bounds](analysis-extraction.md#resource-and-privacy-bounds).
Encrypted or malformed PDFs, invalid pages and exhausted limits offer
**Download original**. Missing files or integrity failures ask for an
administrator's storage check.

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
to change speed, move back or forward, or jump from a timestamp in the
transcript, **Key moments**, or **Audio markers**. A conversation voice note
links to its Audio evidence reader for these tools.

**Follow transcript** highlights the current saved passage and keeps it in view.
Scroll to read elsewhere while the highlight continues updating, then use
**Resume follow** to return to the current passage. Select a saved version to
review its timing and suggestions together. The reader labels coarse timing and
unresolved passages. Supplied transcripts remain readable alongside the recording.

**Key moments** shows AI suggestions such as a claim, commitment, or correction,
with links to the supporting recorded passages. Suggestions come from the
claims and commitments check for the selected transcript version. Normal intake
can queue that check when the transcription and text destinations are configured
and external services are enabled. Saved suggestions stay readable with services off.

**Audio markers** shows local signal measurements, including near-silent ranges
and changes in peak level. With **Skip quiet sections** enabled, the player steps
over sustained near-silence on the original time scale. The control starts off.
Use **Play skipped section** to hear the interval. Explicit seeks and citations
take priority over automatic skipping. A faint sound may fall below the
measurement threshold, so leave skipping off when listening for low-level detail.

Timeline preparation runs through the existing local audio metadata check. An
owner or editor can prepare a missing timeline from the reader. Matching queued
work is reused, and older saved measurements stay available. Native playback and
the transcript remain available as their source and format allow. A valid
transcription can exceed inline playback limits. In that state, use the saved
transcript and the original download. The reader follows existing disclosure
rules for changed or missing files.

### Playback and format limits

Supported inputs for playback and metadata are intact,
uncompressed signed 16-bit little-endian PCM WAV or AAC in M4A with one audio
stream and no video. Both support mono or stereo at 8–48 kHz. Duration must be
positive and at most 30 minutes. Original bytes and decoded signed 16-bit PCM
are each bounded to 16 MiB. Playback serves the validated original without
transcoding. The player explains unsupported formats and flags missing or
checksum-changed recordings. [Transcription](analysis-extraction.md#other-extraction-anchors)
uses the same recording profiles with its own size and duration limits.

Seeking supports one HTTP byte range, including open-ended/suffix ranges.
Invalid/multiple ranges return `416`. The bounded parser validates the entire
recording before returning bytes. Each range request rechecks access and integrity.
M4A decoding uses PyAV and its wheel's FFmpeg libraries in the isolated parser.
Metadata and transcription use decoded PCM while retaining the original-byte
checksum and source timeline. Each transcription run decodes a selected
recording once in the isolated parser, then sends authorized chunks of at most
30 seconds. M4A timestamps must be continuous from zero. Ambiguous timelines
remain unsupported.

## Privacy and validation

Every route requires a verified, currently authorized case member. Viewers may
inspect archived originals. Call playback checks the attachment's exact case and
parent. Preview and playback requests verify file size and SHA-256 before decoding.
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
