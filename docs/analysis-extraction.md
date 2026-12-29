# Document and media extraction

Derived results remain separate from originals. Select a document/image/audio
source or specific retained Phone call/FaceTime audio addition. Metadata-only
calls have nothing to decode/transcribe; supplied transcripts remain independent.

## Supported input profiles

| Operation | Supported input | Output and important limits |
| --- | --- | --- |
| Extract document text | UTF-8 with optional BOM, individual `.eml` files, or unencrypted PDF | Line/page anchors. UTF-8 BOM removal is recorded. PDF pages with usable text retain native text. Pages without native text are flagged for the separate OCR operation. Office formats are unsupported. |
| Inspect image metadata | JPEG and single-frame PNG | Decoded dimensions, raw EXIF/XMP, orientation, device/software claims, capture-time and GPS candidates. An absent timezone is left absent. Raw values stay available alongside interpretations. Multi-picture JPEGs inspect only the primary image with explicitly partial coverage. |
| [Compare two images](#comparing-two-images) | Two retained JPEG or single-frame PNG originals | Exact byte match, possible visual reuse with outlined regions, or an inconclusive comparison. |
| Inspect audio metadata | [Supported WAV or AAC-in-M4A recording](original-previews.md#recordings) | Decoded duration, sample rate, channels and codec. Includes numerical RMS and one-second digital-zero/full-scale sample observations. Supplied values remain separate, with discrepancies disclosed. |
| Read text in images | JPEG/PNG source or scanned PDF page, printed English | Candidate transcription with an exact source or one-based page reference. The model can miss or misread characters. |
| Read QR codes | One retained JPEG or single-frame PNG | Local decoding of up to eight QR regions. [Check the value against the marked source](#qr-exhibit-labels). |
| Find vehicle plates | One retained JPEG/PNG image | Geometric detection and a model reading of a prepared crop for each possible plate. Crops, source rectangles, preparation details and detection scores remain reviewable. This is a bounded heuristic for roughly horizontal rectangular plates with a central Latin text line; other shapes, scripts and layouts can be missed. |
| Transcribe recordings | [Supported WAV or AAC-in-M4A recording](original-previews.md#recordings), English input | Candidate text with source recording intervals and original-timeline chunk offsets. No speaker identity or diarization. |

Uploads queue applicable deterministic file checks. Configured model checks
also run when external services are on. Follow-up analysis and hosted search
use the exact saved extraction.
Verify uncertain material against the original.

## Native PDF statement rows

In **Analysis history** or **Processing**, open **Extract document text** and
select the page’s **statement rows**. Choose a value, field label, heading or
footnote to [see its position on the original page](original-previews.md#documents).
**Back to statement** returns to the selected value. A dash marks an empty or
unresolved cell. Check the page warnings before using a row. **Native page text**
retains the content-stream order used for search and text analysis.

The local check supports two text-only heading sets. Each page has optional
**Account:** and **Period:** labels above a merged **Statement activity** heading,
then seven left-aligned columns in this order.

| Line | Posted | Authorized | Reference | Party | Kind | Amount (CAD) |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | 2026-09-01 | 2026-08-29 | S-10 | Market House* | Purchase | -12.30 |

Line numbers start at 1 and continue across pages. **Authorized** can be blank.
Each row stays separate, including repeats, subtotals and carried balances.
New **Extract document text** runs (version 7) also accept **Booked** for
**Posted** and **Vendor** for **Party** together, in the same positions. In
that layout **Net (CAD)** also supplies the unit. Both layouts recognize
**Amount (CAD)** and **Amount (USD)** on the same page. A bare
**Amount**, a dollar sign or a currency on the next page leaves the unit
unknown. A single trailing footnote beginning with an asterisk and a space
stays with its page. Review the literal marker against the original. The layout
keeps the reported values separate from the [transaction checks](#reported-transactions).

Each label, value and heading occupies one horizontal, printable ASCII text
object. A field label and its value share a baseline. Rows share a baseline
within each line, with cell starts within two PDF units of their heading.
The isolated parser compares PDFium’s object text with pypdf’s page text
ignoring whitespace, then orders cells from top to bottom and left to right.
Overlaps, misplaced values, missing headers, rotated pages, non-text objects
and scans cannot supply verified rows. Ambiguous labels, skipped line numbers,
missing required cells and uncertain units give partial coverage. Text layers
can differ from visible content. Check the original for omissions or conflicts.

From extraction version 4, **Download results** includes a `statement` on
matching page entries. Each cell keeps its literal text, zero-based page
object number and normalized left, top, right and bottom bounds from the
top-left corner. The enclosing entry supplies the one-based page, source and
checksum. Earlier results stay unchanged. Layout is limited to 280 objects per
page, 160 characters per object and 512 KiB across a run. When a page exceeds
the layout budget its native text remains available.

The [generated two-page test](../document/tests/test_statement.py) draws
columns first. All four expected rows matched their original columns and
positions. None appeared as a complete line in the plain-text extraction.
These counts describe this fixture only. The tests also cover withheld
associations, missing pages of table content and access changes.

### Reported transactions

On a supported statement page, **Review** flags unclear fields, possible
duplicates and conflicting references. **Compare** jumps to the matching
line in the same saved result. Select either amount or its heading to check
the original PDF. To compare two statements, select both documents for one
**Extract document text** run. Automatic single-document checks cannot see
another upload. **Run again** creates a fresh result for an older extraction
that has no transaction checks.

Each line supplies at most one entry. The local check accepts calendar dates
in YYYY-MM-DD order, keeping authorization and posting separate. It preserves
the printed sign and two decimal places for CAD or USD amounts with up to
12 whole digits. Purchases, posted replacements and recurring charges expect
a minus sign. Refunds and partial refunds expect a plus sign. Check ambiguous
dates, unknown parties, sign conflicts, missing currencies and unsupported
kinds against the cells. A line with multiple amounts stays unresolved.
A merchant label cannot establish the cardholder’s location. A recurring
charge cannot establish app use.

A matching file checksum warns of a possible copy. Activity rows need a
clear reference for comparison. Exact repeats ignore the line number.
Other matches use the first occurrence of that reference under the same
account label. Without a clear account, comparison stays within one document.
Check different kinds with matching party and currency for related activity.
Other disagreements flag a conflict. Each comparison links one example.
Check the other occurrences before deciding. Replacements and refunds
remain separate, even when the reference matches. Transfers, balances,
subtotals, totals and invoices stay as context. An invoice alone cannot
confirm payment. Pandect never adds these lines together.

To record a correction or reconciliation, **Mark important** on the saved
page and **Add note** with the line number and reference. Open **Notes** there
or under [Important items](cases.md#important-items) for dated decisions and
authors. Add a new note for a revision. Earlier entries stay on that exact
page result across reruns. They never change the statement or its extraction.

**Download results** retains transaction interpretation version 1 under
`transactions` on each checked page. Entries follow `statement.rows` in order
and identify the line cell by its page object number. Above 1,000 retained
rows per run, Pandect skips transaction checks and reports partial coverage.
The existing layout limits can leave fewer rows available. If saved reviews
or comparison links disagree with the retained rows, Pandect withholds the
review column across the run. The statement cells and dated notes remain
available.

In the [synthetic two-page example](../document/tests/test_transactions.py),
four lines on page 2 required finding the purchase on page 1 by hand using
the original cell view. All four now link to that purchase, covering a posted
replacement, a partial refund, a duplicate and an amount conflict. None of
the three unrelated lines on page 2 linked to it. These counts apply only
to this fixture.

### Bank CSV review

[Bank activity](original-previews.md#supplied-bank-csv) is an on-demand
Document preview. It needs permission to inspect the original. It creates no
saved transaction result, inference request or timeline entry. Use only a
permitted file with the stated column meanings. This Canadian CAD pilot
does not identify a bank or infer its conventions.

- Version 1 uses the [Python CSV reader](https://docs.python.org/3/library/csv.html)
  in the existing isolated preview process. Supply UTF-8, optional BOM, commas,
  standard double quotes and one record per LF or CRLF line. Limits are
  64 KiB of decoded UTF-8, 100 data rows, eight fields per row and 160
  printable characters per field. Formulas and URLs stay literal.
- Supply an 8–16 digit account, a reference of up to 40 ASCII letters, digits
  and hyphens beginning with a letter or digit, a description and `CAD`.
  The placeholder `Unknown` cannot identify a transaction.
  Use an explicit sign, up to 12 whole digits and two decimals. Amounts must
  be nonzero. **Pending**, **Purchase** and **Posted replacement** are
  negative. **Partial refund**, **Refund** and **Reversal** are positive.
- A pending entry requires authorization and no posting. Other rows require
  posting. Keep each clock as printed, with its own precision. Use
  `YYYY-MM-DD` or add `THH:MM` or `THH:MM:SS` and a known offset such as
  `-04:00` or `Z`. Compare timestamps at the coarser reported precision,
  accounting for offsets. A date alone supports the printed day only.
  A later posting cannot prove when the card was used. The PDF checks
  retain dates only.
- Within one file, compare exact references, full accounts and descriptions.
  An explicit replacement also needs the same authorization literal and
  signed amount. A refund or reversal needs one posted charge, an equal
  magnitude (smaller for a partial refund) and no earlier posting. Hold a
  credit if either of its clocks precedes the charge authorization, even if
  the charge posting has only a date. Missing counterparts, conflicting
  fields and multiple plausible sequences stay
  unresolved. Exact repeated fields link to the first occurrence when
  otherwise clear. Different references can represent equal purchases.
  Evaluate balances, invoices and transfers in the PDF layout or by hand.

The [generated statement](../document/tests/test_bank_csv.py) preserves
nine lines and all 72 fields including blanks, with masking. One pending
entry links to its replacement, the partial refund to that posting, the
reversal to its purchase and a repeated line to its first occurrence.
Two further equal purchases stay separate. An unsigned amount needs review.
The preview avoids retyping the fields and supplies four two-way comparisons.
Ordinary text requires the reviewer to find these rows by hand.

### Statement coverage decision

The [generated PDF checks](../document/tests/test_booked.py) compare
the original layout, renamed headings, a five-row net statement, switched
columns with shifted amounts and two amounts drawn over each other.
There are 12 clear rows and one unreadable amount row. Counts include
a total and a carried balance as context.

| Local method | Clear rows found | Missed | Misplaced amounts | Fields to type | Scripted review |
| --- | ---: | ---: | ---: | ---: | ---: |
| Earlier PDF headings | 2 | 10 | 0 | 57 | 920 ms |
| Paired heading aliases | 9 | 3 | 0 | 19 | 919 ms |
| Experimental overlap with known grid | 12 | 0 | 0 | 0 | 868 ms |

Each method withheld the ambiguous amount. The first two withheld the
whole affected page. The experiment used the [largest overlap step in Statistics Canada's SLICEmyPDF](https://github.com/StatCan/SLICEmyPDF/blob/d135ad2133451e1d2cf4b63bb479dbf6a2edbfbc/slicemypdf/slicemypdf.py#L883-L919)
with PDFium text objects. Given the table location and regular spacing,
use each heading start minus two points as a column edge. Place row edges
15 points above and five below each numbered baseline. Assign each object
by the largest fraction of its area inside a cell, sort by row and column,
reject a row with multiple amounts and check each signed amount against
the original. The full SLICE tool and automatic grid detection were not
tested. Keep the small heading change. Reconsider reconstruction only
with representative authorized layouts and a way to verify the grid.
No new PDF tool or service is required.

For a repeatable comparison, use the five PDF pages in the order above
and the nine CSV rows separately. Start with a review form prefilled from
each method, or empty for manual CSV entry. In Chromium, check every field
against the fixture, fill each missing nonblank value, then check or hold
the row. Skip the conflicting amount row's fields and mark the row for
review. Rotate the methods, warm up once and take five runs per method.
Medians above exclude loading and parsing. The same script needed 65 entries
and 684 ms for manual CSV input, versus zero entries and 602 ms with the
preview. The useful difference was fewer fields to type. The PDF timing
difference between the two heading sets was negligible. These automated
checks do not measure human review time or accuracy on real statements.

A supplied file covers only the rows and dates the exporter included.
It cannot show a pending entry that disappeared before export. Preserve
the file, source date and supplier under the case's retention rules.
There is no provider quota or per-file charge. Supporting a different
bank requires a new sample, mapping and regression checks.

A supplied OFX file could improve repeat detection. Scope the
[transaction ID](https://financialdataexchange.org/wp-content/uploads/2025/12/OFX-Banking-Specification-v2.3.pdf#page=86)
to institution and account. [OFXTree](https://ofxtools.readthedocs.io/en/stable/parser.html)
also exposes reported posting dates and amounts. Defer until there is a
permitted sample and review the exact parser and its
[GPL-3.0-only package metadata](https://pypi.org/project/ofxtools/) before
distribution. No OFX parser was installed.

Do not connect a live account for this trial. [Plaid Transactions](https://plaid.com/docs/api/products/transactions/)
can return changes and removals. Its [developer policy](https://plaid.com/developer-policy/)
prohibits spying. Require an approved purpose, written terms, authorization,
[Canadian institution and product coverage](https://plaid.com/docs/institutions/),
retention and revocation controls and a known ongoing price before considering
a connection. Check [monthly Item billing](https://plaid.com/docs/account/billing/)
and the [production quote](https://support.plaid.com/hc/en-us/articles/16110502116887-What-are-Plaid-s-prices-and-pricing-plans-and-how-do-they-differ).
These sources were reviewed on 29 December 2026. No account was connected.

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
results and works with external services off.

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
locally. The searchable headers are decoded and unfolded. The body prefers plain
text, falling back to text extracted from HTML. HTML layout, scripts, embedded
resources, links in attributes and other non-text content are excluded. No URL is
fetched. The retained result and reader disclose when alternate bodies,
attachments or other MIME parts were skipped, when conversion was lossy, and when
decoding problems were detected. Consider them when assessing search coverage.

Open **Skipped email parts** on the [original](original-previews.md#documents)
or the saved extraction to see each omitted part’s reported name, MIME type
and disposition when available. Part 1.2 is the second child of the first
part. Forwarded messages and attached containers each appear once. Their
contents stay in the original. Pandect does not unpack archives, run scripts,
follow references or offer separate attachment downloads.

**Raw email headers** shows the selected fields before decoding, plus Sender,
User-Agent, X-Mailer and selected MIME fields when supplied. Compare repeated
headers and conflicting file names here. The parser preserves encoded words
and folded values, normalizes field separators and escapes null and invalid
bytes. Use the original for exact bytes. The decoder accepts spaces and tabs
around a supported transfer encoding. Ambiguous or compressed parts cannot
supply the message body.

From extraction version 5, **Download results** includes `email_manifest` on
the email entry alongside its source, checksum and parser version. Earlier
results stay unchanged. Inspected part headers share 64 KiB of normalized
UTF-8 per email, including a colon, a space and a line feed per field and
the full escapes for null and invalid bytes.
Over-limit headers or structure leave the email unsupported. Inventories
share 512 KiB per extraction run. When an inventory does not fit, the message
text remains available with partial coverage.

The inventory adds no searchable text. On the
[synthetic email](../document/tests/test_email.py), it listed all three named
attachments and the alternate HTML body. The previous text and skipped count
identified none of the names. This comparison covers only that fixture.

Search and follow-up analysis cite the retained extraction and the original email
file. Headers are claims in the email and can be missing or forged. They do not
create case people, establish sent time, or verify the sender. Downloading the
original preserves exact bytes, including attachments. Add attachments separately
for analysis. Mailboxes (`.mbox`, `.pst`) and Outlook `.msg` are unsupported.

The isolated parser bounds originals to 16 MiB, top-level headers to 64 KiB,
MIME structure to 128 parts and 12 levels, and decoded text to 2 MiB. The usual
case settings govern any later AI analysis of the retained text.

## Compare PDF text

From **Case overview → Analyze evidence → Compare PDF text**, choose one saved
**Extract document text** result for each of two unencrypted PDFs. Each needs
some native text. Run extraction again if an older result includes OCR. The
comparison runs locally on those versions and keeps both originals unchanged.

Open a document title to inspect its saved extraction, or **Open original**
to see the [cited PDF page](original-previews.md#documents). A and B identify
the two selections. Neither the labels nor file dates establish revision
order or authorship. Check the highlighted span from the first differing
character through the last, including any unchanged words between them.
Pandect rechecks each quoted passage and page against the selected extraction.
If a citation no longer matches, Pandect blocks the download and withholds
the finding from previews, the result reader, Evidence chat and hosted search.

- **Reordered passage** means that two individually matched passages appear
  in opposite relative order. A shifted page number alone does not count.
  Repeated wording can come from a template. Repeated occurrences pair in
  reading order and cannot establish reordering.
- **Unmatched wording** may reflect an addition, removal, line break or
  extraction difference. The other link opens a nearby match for context.
  If no passages pair, the comparison draws no conclusions about changes.
- **Page without native text** links to an extraction gap and its original.
  The result shows partial coverage. Native text can omit images or differ
  from visual reading order. The comparison does not assess layout.

The check splits each page at line breaks and likely sentence endings. It
uses the [repeated wording rules](analysis-communications.md#supported-text-operations)
to match word and number sequences, retaining case and punctuation in the
quotations. For remaining passages of 5–1,000 tokens, at least 85% ordered
alignment can suggest a change when each side has just one candidate.
Competing candidates stay unmatched. The limits are 100,000 characters in
total and 250 passages and 5,000 tokens per PDF. Exceeding a limit stops
the comparison without publishing a partial list of matches.

The [generated comparison fixture](../document/tests/test_comparison.py)
checks two statements with a repeated form. **Find repeated wording** returns
one shared form passage. **Compare PDF text** also locates the changed time,
two reordered passages, one unmatched passage in each document and a missing
text layer. These checks cover the fixture only. They do not estimate
accuracy on case material.

## Source anchors and interpretation

### Visible structure in images

Older OCR results with saved layout retain their word spans, reading order,
confidence scores and private previews. The current vision method anchors
candidate text to the original image or PDF page.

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

Pandect corrects the perspective and crops the central line of each region.
For each available crop, Pandect sends only the prepared JPEG
through the [configured vision route](analysis.md#external-ai-configuration).
This includes weak regions. **Finding details** shows the corner positions,
crop bounds, enhancement settings and model. **Download results** includes
the normalized original rectangle and checksums of the original and prepared
JPEG. The private source preview and processed crop can be omitted at the
byte limit.

From method version 4, only a complete, single reading at or above the filter can
enter extracted text. It must have 3–12 ASCII letters or digits with optional
single spaces or hyphens between characters. The derived comparison key removes
those separators and uppercases letters for [repeated identifiers](analysis.md#repeated-identifiers)
and [sighting groups](analysis.md#sighting-groups). A reading flagged partial, a question mark,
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

### QR exhibit labels

To match a photographed exhibit tag to an inventory entry when the tag has
no printed number, open the image and choose **Analyze evidence → Read QR
codes**. Owners and editors can start this local check. Case members can open
the saved result in **Processing** or **Analysis history**. Choose a region to
see its value, the outlined area and the link to the original. Use **Back to
finding** to return. A match alone cannot verify the tag or its contents.

The reader displays printable UTF-8 as literal text. Blank values, control
characters and other unsupported bytes appear in hexadecimal. Links and instructions
stay inert. **Finding details** includes any [identifier spans](analysis-communications.md#supported-text-operations)
within the decoded value. **Download results** keeps the exact value, QR
symbology, original checksum and normalized rectangle. QR results stay out
of hosted search and Evidence chat.

The isolated parser checks the primary picture once. It flattens transparency
on white and uses a JPEG copy up to 1,024 pixels on the longest side, in
original pixel orientation before EXIF rotation. OpenCV locates possible codes
in grayscale and checks up to eight regions from left to right. The saved
preview marks the same pixels used for decoding. The original stays unchanged.
The result lists unreadable regions and discloses omitted regions or pictures.
Small, blurred or damaged symbols can escape detection entirely. **No QR code
detected** cannot rule them out. Linear barcodes are outside this check.

In the [synthetic evaluation](../image/tests/test_qr.py), none of six labels
had a printed identifier. The local check recovered all six values
exactly across clear, quarter-turned, enlarged, paired and simulated camera
images. The camera fixture added perspective, blur and JPEG compression.
Each rectangle edge fell within 1% of the expected image dimension. A damaged
region beside a readable code returned no value. A more heavily damaged
code escaped detection in the pilot. A blank image had no detections and
a GIF was unsupported. A nine-code grid reported one omission.
This saves an export to a separate reader for this specific task. It supports
checking a selected exhibit on demand, with no scan of every upload. These
fixtures do not establish accuracy on real photographs or investigator time
savings.

### Other extraction anchors

PDF findings open the original at the cited one-based page. Native text order
can differ from visual order. When a page has usable native text, extraction
preserves it and skips any text inside images on that page. A separate OCR
run renders only scanned pages and records the PDFium version, source page,
submitted JPEG checksum and model. The original remains in case storage.

Image recognition prepares a JPEG up to 2,048 pixels on its longest side.
Preparation strips EXIF/XMP and composites transparency on white. A check can
read at most 16 images or scanned pages and records omissions as coverage gaps.

EXIF/XMP are unverified claims. Only `DateTimeOriginal` with its own optional
`OffsetTimeOriginal` supplies a capture candidate. `DateTime` describes
modification. Times without offsets keep their unknown timezone. Older checks
could combine these fields, so the reader labels those times **Legacy EXIF time**.
Inspect the raw tags or run a new metadata check to distinguish them.
Invalid GPS remains raw without coordinates.
Metadata/geotags or agreement with supplied fields prove neither authenticity
nor presence. Large/deep values show labelled prefixes/counts/omitted-depth markers;
bounded views never replace original bytes.

### Transcription and audio measurements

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

### Compare recordings and transcripts

Choose **Compare recordings and transcripts** under **All analysis methods**.
Select two Audio originals or recordings attached to Phone calls or FaceTime
calls. The local worker checks both original files against their retained
sizes and SHA-256 checksums. As in the duplicate report, it compares the
recording bytes, excluding call and attachment record hashes. A match can
indicate shared material. Different bytes leave excerpt reuse, overlap and
re-encoding unresolved. Both originals and their attribution stay separate.

For a wording dispute, open a recording with at least two saved transcripts
and choose **Compare versions**. Keep the version you were reading checked and
choose another. Open a difference to review both quoted passages. Each
transcript link opens its saved entry. **Open original** opens the
[recording reader](original-previews.md#review-a-recording) at that version
and interval. Listen before relying on either candidate.

The comparison pairs unique, non-overlapping segments with identical start
and end times on that exact recording. It ignores surrounding whitespace
and keeps case, internal spacing and punctuation. The first 500 differing
intervals have individual links. The summary counts all aligned intervals
and differences. Gaps, coarse timing and ambiguous or unmatched intervals
remain unaligned. Supplied transcripts lack verified recording times and are
excluded. Missing or changed originals prevent a new result. The comparison
retains a checksum of each selected transcript's ordered entries. If an entry
changes, moves or disappears, the saved comparison is withheld. This check
uses retained versions locally and makes no new transcription request.

### Compare transcription on selected intervals

From a saved transcription, choose **Compare transcription**. Select up to six
non-overlapping intervals on one original, each up to 30 seconds. Enter
custom times or use the suggested sample. Choose some previously transcribed and quiet intervals to
check both missed words and unsupported insertions. Listen to each target and
its nearby context before viewing candidates. Record the words you can hear
(up to 500 characters per interval), no speech, unclear speech, or an
indeterminate result. The listening copy uses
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

## Comparing two images

In **Images**, choose **Compare two images**. Owners and editors can also
start from **Analyze evidence** on an active image to preselect it. Choose two
different active originals from this case. The worker verifies each file and
compares just this pair locally. The comparison stays out of hosted search and
Evidence chat. The files together must fit the 16 MiB standard limit or the
configured lower limit. The [isolated parser limits](#resource-and-privacy-bounds)
apply. Multi-picture JPEGs give partial coverage of the primary picture only.

**Exact byte match** means both files have identical bytes. **Possible visual
reuse** marks aligned detail in different files. Each outline encloses the
consistent points on that image. The enclosed pixels can still differ.
Follow either title to the original. **Finding details** includes the checksums,
software versions and measurements. A shared template can match even when the
text differs. Small crops, repeated patterns and images with little detail can
give **Image comparison inconclusive** even when pixels were reused. Similarity
establishes neither origin, identity nor alteration.

Version 2 applies EXIF orientation, composites transparency on white and uses
grayscale from quality-90 JPEG previews up to 1,024 pixels per side. The 64-bit
hash compares the low 8 × 8 DCT coefficients of a 32 × 32 sample to their
median. Its Hamming distance is for reference. A candidate requires all of
the following.

- Up to 2,000 ORB features per preview, with a 20-pixel edge threshold, yield
  mutual matches with a nearest-to-next Hamming distance ratio below 0.75 in
  both directions. A RANSAC fit of rotation, uniform scale and translation must
  align at least 24 pairs and half the matches within three pixels on the
  smaller preview.
- The convex hull of consistent points covers at least 2% of each preview
  and at least 16% of one. A crop can occupy a small part of the original.
  At least 95% of one image must overlap the other at the aligned scale.
  Either image can be the crop, even if enlarged before saving.
- Detail has cosine similarity of at least 0.90 across the overlap and 0.80
  in each measured quadrant of its bounding rectangle. Detail is the difference
  between Gaussian blurs with standard deviations of one and three pixels.
  The comparison excludes the eight-pixel rim along the warped boundary.
- At least three quadrants must have measurable detail on both sides. One
  quadrant may instead have matching flat tones. On the 0–255 grayscale,
  both standard deviations and the difference between means must each be
  at most one level. **Finding details** counts matching flat quadrants
  separately and reports the lowest correlation among measured quadrants.

Saved version 1 results retain their original rule. They used up to 1,200 ORB
features, required 8% point coverage on both previews and checked detail across
the overlap without a minimum overlap or separate quadrant checks. Start a new
comparison to apply version 2.

### Generated image comparisons

In the [circles example](../image/tests/similarity_scenes.py) at seed 1003,
the shared-banner lookalike scored better by hash distance (26 bits) than the
genuine 488 × 318 crop (40). Version 2 found 519 aligned pairs on the
lookalike, but their hull covered under 7% of each image. The genuine crop
had 390 aligned pairs covering 27.9% of the original and 62.2% of the crop.

The replay used six generated designs at 720 × 480 and seeds 3000–3019.
Each count is the number flagged as possible reuse.

| Comparison | Version 1 | Version 2 |
| --- | ---: | ---: |
| Crop to 280 × 190 | 0/120 | 96/120 |
| Crop to 488 × 318 | 104/120 | 108/120 |
| Resize to 420 × 280 | 120/120 | 120/120 |
| PNG to quality-35 JPEG | 120/120 | 120/120 |
| Quality-85 JPEG saved again at quality 35 | 120/120 | 120/120 |
| Similar layout, changed design with the same banner, or unrelated image | 0/360 | 0/360 |

Repeated text accounted for 17 of the 24 missed small crops. For larger
crops, version 2 gained five matches and lost one. On the text example at
seed 3014, 82 of 166 pairs aligned, one short of half.

Another 720 comparisons used seeds 7000–7019. Version 2
found 95/120 randomly positioned crops (240–320 × 160–220), 64/120 after a
90° rotation and 20/120 after doubling each dimension. It flagged 0/120 crops
from another design, 0/120 sharing a heading and 0/120 composites in which
only 180 of 280 columns came from the original.

For seeds 3000–3004, each design had its lower-right quarter painted white.
Version 2 flagged all 30 JPEG copies and 30 resizes. It left all 90 controls
inconclusive when one copy added a small **ID** in that quarter, one changed
the fill to black, or both had two blank quarters. In a separate check of
seven flat gray tones, one JPEG copy was missed. Its aligned mean of 190.99
differed from the original 192 by just over one level.

In 15 further pairs, a centred illustration and heading appeared on both
pages but the decision changed from **approved** to **rejected**. Four pairs
matched, all with a shared illustration covering 25% or 36% of the page.
Check the wording before treating a visual match as corroboration.

To repeat the version 2 replay and random crops, use the
[validation environment](validation.md#local-checks). The local trials used
Pillow 13.0.0, OpenCV 5.1.0 and NumPy 2.5.4.

```sh
uv run --locked --env-file .env python manage.py shell --settings=config.tests.settings <<'PY'
from image.tests.similarity_scenes import crop_trials, evaluate, jpeg_recompression
print(evaluate())
print(evaluate(jpeg_recompression))
print(evaluate(crop_trials, seeds=range(7000, 7020)))
PY
```

### Photograph comparisons

An independent check used 18 photographs chosen before scoring. Seven came
from the [scikit-image collection](https://scikit-image.org/docs/0.26.x/api/skimage.data.html)
at [revision ee0a7a3](https://github.com/scikit-image/scikit-image/tree/ee0a7a3ebd9ac8c2602f40e55bc015a3c8a81ae8/src/skimage/data)
(brick, Chelsea, clock, coffee, grass, gravel and Hubble deep field).
The other 11 were [Wikimedia Commons photographs](https://imageloadlab.com/image-credits/)
verified against the [Image Load Lab checksums](https://imageloadlab.com/wp-content/uploads/2026/10/photos-corpus.csv)
(animal-fur, architecture, bird, car, city-night, coffee, flower, food,
landscape, market and street-sign).

The small crop used box `(220, 190, 500, 380)` at 720 × 480 and the same
proportions on each oriented original. Version 2 flagged 14/18 at native
size and 16/18 after centre-fitting to 720 × 480. Version 1 flagged none
in either set. Both versions flagged 17/18 each for larger crops, resizes
and recompression, and 0/18 for crops after heavy blur.

Both versions left all 55 controls inconclusive, including 18 pairs of
disjoint regions, 18 unrelated pairs, 18 pairs sharing a banner and one pair
of different coffee photographs. Reversing all 163 pairs preserved decisions,
measurements and regions. All 47 version 2 crop matches outlined points inside
the known source crop. These related variants cannot establish accuracy on
case material.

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
