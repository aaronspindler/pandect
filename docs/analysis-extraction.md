# Document and media extraction

Derived results remain separate from originals. Select a document/image/audio
source or specific retained Phone call/FaceTime audio addition. Metadata-only
calls have nothing to decode/transcribe; supplied transcripts remain independent.

## Supported input profiles

| Operation | Supported input | Output and important limits |
| --- | --- | --- |
| Extract document text | UTF-8 with optional BOM, individual `.eml` files, or unencrypted PDF | Line/page anchors. UTF-8 BOM removal is recorded. PDF pages with usable text retain native text. Pages without native text are flagged for the separate approved OCR operation. Office formats are unsupported. |
| Image metadata | JPEG and single-frame PNG | Decoded dimensions, raw EXIF/XMP, orientation, device/software claims, capture-time and GPS candidates. An absent timezone is left absent. Raw values stay available alongside interpretations. Multi-picture JPEGs inspect only the primary image with explicitly partial coverage. |
| Audio metadata | [Supported WAV or AAC-in-M4A recording](original-previews.md#recordings) | Decoded duration, sample rate, channels and codec. Includes numerical RMS and one-second digital-zero/full-scale sample observations. Supplied values remain separate, with discrepancies disclosed. |
| Read text in images | JPEG/PNG source or scanned PDF page, printed English | Candidate transcription with an exact source or one-based page reference. The model can miss or misread characters. |
| Find vehicle plates | One retained JPEG/PNG image | Geometric detection and a model reading of a prepared crop for each possible plate. Crops, source rectangles, preparation details and detection scores remain reviewable. This is a bounded heuristic for roughly horizontal rectangular plates with a central Latin text line; other shapes, scripts and layouts can be missed. |
| Transcription | [Supported WAV or AAC-in-M4A recording](original-previews.md#recordings), English input | Candidate text with source recording intervals and original-timeline chunk offsets. No speaker identity or diarization. |

Uploads queue applicable deterministic file checks. Configured model checks
also run when external services are on. Follow-up analysis and hosted search
use the exact saved extraction.
Verify uncertain material against the original.

## Reviewing image metadata and OCR

Open an image from **Images** to inspect its decoded dimensions and any saved
camera, capture-time, orientation, and GPS claims. **Raw EXIF and XMP** opens
the retained metadata values and **File details** shows the filename, size,
date added, and checksum. A capture time without a time zone is marked in the
panel. When a check inspected only part of an image, the panel shows the
coverage it recorded.

The panel reads results from the exact image and its recorded checksum, even
when a check covered several images. Archived images show the matching saved
result as history. A missing, pending, or failed check is a separate status from
a saved result that found no embedded metadata. Opening the panel reads saved
results and works with External AI off.

Open **Analysis history** on an image or document to review its saved
**Inspect image metadata** or **Read text in images** results. You can also open
these runs in **Processing**. Use [case search](cloudflare-search.md) to find OCR
passages linked to the saved extraction and its source image or PDF page.

Existing links and [Important marks](cases.md#important-items) open the exact
saved entry. **Download results** keeps the result and its provenance in JSON.

**Handwriting and mixed text remain unsupported.** Check the original even if
**Read text in images** says **Complete**. OCR reports uncertainty for a whole
image or page and cannot tell you which handwritten words or scripts it missed.

OCR v7 (Python 3.14.9, Pillow 13.0.0) prepared 12 synthetic English pages.
We used one JPEG and one PNG each for handprint, cursive, mixed print and
handwriting, blurred writing, blank pages and 90° rotation. Fonts simulated
the writing. An independent assistant read the prepared JPEGs without seeing
the answers. It made one capitalization error across 17 legible lines, with
no words added or omitted. It left both blurred lines unresolved and both
blank pages empty.

No OCR model ran, so recognition accuracy remains unknown. Before adding a
profile, test the approved vision model and route against independent
transcripts of real English handwriting from multiple writers. Measure
omissions, substitutions, invented text and unflagged gaps by layout,
including rotated, unreadable, blank and unsupported-script controls.

## Email extraction

Upload one `.eml` file as a Document. **Extract document text** reads selected
message headers (From, To, Cc, Bcc, Date, Subject and Message-ID) and one body
locally. The displayed headers are decoded and unfolded. The body prefers plain
text, falling back to text extracted from HTML. HTML layout, scripts, embedded
resources, links in attributes and other non-text content are excluded. No URL is
fetched. The retained result and reader disclose when alternate bodies,
attachments or other MIME parts were skipped, when conversion was lossy, and when
decoding problems were detected. Consider them when assessing search coverage.

Search and follow-up analysis cite the retained extraction and the original email
file. Headers are claims in the email and can be missing or forged. They do not
create case people, establish sent time, or verify the sender. Downloading the
original preserves exact bytes, including attachments. Add attachments separately
for analysis. Mailboxes (`.mbox`, `.pst`) and Outlook `.msg` are unsupported.

The isolated parser bounds originals to 16 MiB, top-level headers to 64 KiB,
MIME structure to 128 parts and 12 levels, and decoded text to 2 MiB. The usual
case settings govern any later AI analysis of the retained text.

## Source anchors and interpretation

### Visible structure in images

Older OCR results with saved layout retain their word spans, reading orders, confidence scores and private previews. The current vision method returns candidate text anchored to the original image or PDF page.

### Vehicle plate candidates

Open **Find vehicle plates** in **Processing** or the image's **Analysis
history**. Check the proposed text against the processed crop and the marked
region on the source image. The image title opens the original. **Back to
finding** returns to that reading. A matching string cannot establish vehicle
identity, ownership or driver presence.

OpenCV checks up to 1,000 contours locally and keeps up to five rectangular
regions. The score measures shape and character alignment. Even a high score
can describe a sign. **Show weak regions** reveals candidates below 50/100.
No detected region, a skipped crop and a crop with no readable plate text are
separate outcomes. None rules out a plate.

For each available crop, Pandect sends only the prepared central-line JPEG
through the [configured vision route](analysis.md#external-ai-configuration).
This includes weak regions. **Finding details** shows the corner positions,
crop bounds, enhancement settings and model. **Download results** includes
the normalized original rectangle and checksums of the original and prepared
JPEG. The private source preview and processed crop can be omitted at the
byte limit.

From method version 4, only a complete, single reading at or above the filter can
enter extracted text. It must have 3–12 ASCII letters or digits with optional
single spaces or hyphens between characters. The derived comparison key removes
those separators and uppercases letters for [repeated identifiers and sighting
groups](analysis.md#sighting-groups). A reading flagged partial, a question mark,
other punctuation, competing readings such as B/8, or another line keeps the
reading out of search and matching. Pandect shows up to four model alternatives
without generating substitutions. Visible jurisdiction wording from the crop
is a separate clue for review. Headers can fall outside the crop. No jurisdiction,
registration format, stacked layout or other script has been validated.

Versions 1–3 retain their results, passages and derived references. Earlier
partial or ambiguous text may still appear in searches and saved extractions.
Current comparisons exclude weak regions, readings marked incomplete and
lines outside this profile. This also applies to identifiers extracted from
those readings. If a saved extraction used an excluded reading, an identifier
from that image can count only when its saved source and citation agree and
the cited range in an eligible reading contains the exact identifier. Other
eligible regions in the same image can still count. A saved sighting proposal
relying on an excluded reading keeps its history with further review closed.
Check the original and use **Run again with current rules** to create a
separate reading.

#### Generated plate checks

The [generated scenes](../image/tests/testing.py) and [region and response
tests](../image/tests/test_plates.py) exercise two separate stages.

| Stage | Observed result on these fixtures |
| --- | --- |
| Local detection, eight plate scenes | Five regions passed the filter. The straight and 8° plates, obscured suffix, blended B/8 and unreadable row all had rectangle edges within four original pixels of their targets. A 40° plate, cropped frame and six-pixel Gaussian blur produced no region. |
| Local detection, three negative controls | The empty scene produced no region. A blank panel fell below the filter. An EXIT ONLY sign passed it. |
| Scripted vision responses for seven crops | Two complete lines entered extracted text. The partial, B/8 and weak-panel readings stayed available for review. Empty responses for the unreadable row and sign supplied no text. |

The local baseline used OpenCV 5.1.0 and Pillow 13.0.0. The responses were
mocked. These checks measure neither live transcription accuracy nor performance
on real plates. A model can return a plausible but incorrect complete line.

### Other extraction anchors

PDF findings open the original at the cited one-based page. Native content-stream
order may differ from visual order. When a page already has usable native text,
extraction preserves it and does not search separately for text inside images on
that page. A separate approved OCR run renders only scanned pages, recording the PDFium version, source-page anchor, submitted JPEG checksum and model. The original remains in case storage.

Image recognition prepares a JPEG up to 2,048 pixels on its longest side. Preparation strips EXIF/XMP and composites transparency on white. A check can read at most 16 images or scanned pages, and records omitted sources or pages as coverage gaps.

EXIF/XMP are unverified claims. Only `DateTimeOriginal` with its own optional
`OffsetTimeOriginal` supplies a capture candidate. `DateTime` describes
modification. Times without offsets keep their unknown timezone. Older checks
could combine these fields, so the reader labels those times **Legacy EXIF time**.
Inspect the raw tags or run a new metadata check to distinguish them.
Invalid GPS remains raw without coordinates.
Metadata/geotags or agreement with supplied fields prove neither authenticity
nor presence. Large/deep values show labelled prefixes/counts/omitted-depth markers;
bounded views never replace original bytes.

Transcription prepares one validated PCM copy of each selection in the isolated
parser. It supports originals up to 64 MiB and 45 minutes. The parser keeps the
native profile where it fits within the space needed for 45 minutes of 16 kHz
mono audio. For larger decoded recordings it prepares mono audio at up to 16 kHz.
AAC without a declared duration keeps its native audio profile. The parser
checks both duration and decoded bytes as frames arrive.
The result records both audio profiles when conversion occurs. Review the
original for details reduced by conversion.
Pandect sends self-contained WAV chunks up to 30 seconds under the
[installation's external AI usage limits](analysis.md#limits-retention-and-recovery).
It validates segment times against chunks and offsets them onto the original
timeline.
Chunk-only text has labelled coarse intervals and partial coverage. Timed-segment
gaps and nonzero signals yielding empty text remain unresolved. All-zero PCM
chunks are skipped. When conversion was used, these intervals remain unresolved
because conversion can suppress a signal. Zero/near-full-scale observations
diagnose no silence, editing, dropout, noise, speech or event. Reported call
duration never substitutes for recording duration.

The audio metadata check and the recording reader's timeline preparation both
store a versioned, bounded waveform and playback markers for the exact original
recording. Timeline preparation measures the decoded source channels in blocks
and publishes one timeline without individual one-second findings. A near-silent
range requires at least two seconds with all channel peaks at or below eight
signed 16-bit sample units (about −72 dBFS). Playback retains 0.2 seconds at each
edge. Quiet ranges support optional playback skipping, and measured peaks can
guide further listening.
The recording reader keeps spoken suggestions tied to the exact saved
transcript and offers each cited interval on the same original time scale.
See [reviewing a recording](original-previews.md#review-a-recording).

### Compare transcription on selected intervals

From a saved transcription, choose **Compare transcription**. Select up to six
gaps or control intervals on one original, enter custom times, or use the
suggested sample. Choose some previously transcribed and quiet intervals to
check both missed words and unsupported insertions. Listen to each target and
its nearby context before viewing candidates. Record the words you can hear,
no speech, unclear speech, or an indeterminate result. The listening copy uses
16 kHz mono. The original remains available for review.

After confirmation, Pandect sends only prepared audio windows to the current
configured transcription destination. It compares 8 kHz and 16 kHz on the
same 30-second grid, and 16 kHz with each target centered where possible. The
listening reference stays in the case. Processing retains the model, original
audio checksum, original-time bounds, audio preparation details, prepared WAV
checksums and successful request receipts.

Review the three candidates side by side and play a disputed interval. Scores
count word additions, omissions and substitutions against the independently
heard reference. An excerpt with ambiguous timing or unclear speech stays
unscored. Recovered and lost words are measured against the comparison's 8 kHz
variant on jointly scored targets. Overlap matches use wording and original-time
position to help locate candidates for review. Failed windows leave their
scores unavailable. To run again, start a new listening review and confirm the
transfer. The comparison stays separate from earlier transcripts and the case's
indexed passages.

New transcription results retain validated word timings when the model provides
them. Result measurements distinguish affected chunks, uncovered intervals and
uncovered seconds. A gap between timed text can include a pause or an uncertain
timestamp as well as missed speech.

## Resource and privacy bounds

Private-storage reads allow 16 MiB or the configured lower limit for standard
checks and up to 64 MiB for transcription. Timeline preparation accepts seekable
originals up to the retained-file limit. All reads verify size and file-byte
SHA-256. Call audio uses its **audio-byte** checksum. Call-record and
attachment-manifest hashes have different domains.

Fresh isolated-mode Python parsers receive stdin bytes or a read-only seekable
original without case records, paths, Django settings or provider secrets.
Stderr is discarded and safe codes replace exceptions. Workers stop and reap
standard parser process groups after 20 seconds with a 15-second CPU limit.
Timeline preparation can run for up to five minutes. Core dumps are disabled and
descriptors are bounded.
Output uses a private temporary file that closes on success or failure. Structured
output is limited to 8 MiB. For transcription, the parser can also return up to
86,400,000 bytes of validated PCM through that file, the amount needed for the
maximum 45 minutes at 16 kHz mono. Linux enforces 1 GiB address space. macOS
samples group RSS and terminates above 1 GiB, without a hard instantaneous ceiling.

Format limits: 100 PDF pages, 4 MiB/decompressed stream, 16 MiB accumulated streams,
2 MiB derived text, 50 million image pixels, 256 KiB image metadata and 30 minutes
of decoded audio for metadata. Decompression warnings fail closed.
Unsupported encodings, encrypted PDFs, malformed or truncated files and limits
produce visible outcomes or recoverable failures. Original files remain intact
and results record incomplete coverage.

PDF OCR renders one page at a time. OCR sends prepared images, and transcription
sends bounded recording chunks, through the
[configured AI Gateway route](analysis.md#external-ai-configuration). The client
checks access, source eligibility, external services, and pinned execution before each
request. The worker repeats those checks before publication.

Primary references:

- [pypdf extraction/content-stream limits](https://pypdf.readthedocs.io/en/stable/user/extract-text.html).
- [Pillow metadata](https://pillow.readthedocs.io/en/stable/reference/Image.html) and [parser security](https://pillow.readthedocs.io/en/stable/handbook/security.html).
- [Workers AI Whisper profile](https://developers.cloudflare.com/workers-ai/models/whisper-large-v3-turbo/).
