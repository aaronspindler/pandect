# Document and media extraction

Derived results remain separate from originals. Select a document/image/audio
source or specific retained Phone call/FaceTime audio addition. Metadata-only
calls have nothing to decode/transcribe; supplied transcripts remain independent.

## Supported input profiles

| Operation | Supported input | Output and important limits |
| --- | --- | --- |
| Extract document text | UTF-8 with optional BOM, individual `.eml` files, or unencrypted PDF | Line/page anchors. UTF-8 BOM removal is recorded. PDF pages with usable text retain native text. Pages without native text are flagged for the separate OCR operation. Office formats are unsupported. |
| [Find a file in email attachments](#find-a-file-in-email-attachments) | One file and 1–8 individual `.eml` Documents | Compare verified size and SHA-256 with named Base64 attachments. |
| [Check email references](#check-email-references) | Selected `.eml` originals | Claimed parents and thread context, grouped by exact ID. |
| [Check report exhibits](#check-report-exhibits) | PDF report, its IPED CSV and optional files | Cited exhibit labels, missing rows, candidate files and byte comparisons. |
| Inspect image metadata | JPEG and single-frame PNG | Decoded dimensions, raw EXIF/XMP, orientation, device/software claims, capture-time and GPS candidates. An absent timezone is left absent. Raw values stay available alongside interpretations. Multi-picture JPEGs inspect only the primary image with explicitly partial coverage. |
| [Check file formats against DROID](#check-file-formats-against-droid) | One supplied CSV and one to eight other documents or images | Compare reported identifications with preview checks locally. Keep unmatched rows separate. |
| [Compare event notices](#compare-event-notices) | Two retained Event JSON-LD public excerpts | Reported schedule, status and venue with field citations and separate publication and collection times. |
| [Compare two images](#comparing-two-images) | Two retained JPEG or single-frame PNG originals | Exact byte match, possible visual reuse with outlined regions, or an inconclusive comparison. |
| [Check a BagIt delivery](#check-a-bagit-delivery) | One self-contained BagIt 0.97 or 1.0 ZIP document | Local SHA-256 receipt for payload files and named metadata. |
| Inspect audio metadata | [Supported WAV or AAC-in-M4A recording](original-previews.md#recordings) | Decoded duration, sample rate, channels and codec. Includes numerical RMS and one-second digital-zero/full-scale sample observations. Supplied values remain separate, with discrepancies disclosed. |
| Read text in images | JPEG/PNG source or scanned PDF page, printed English | Candidate transcription with an exact source or one-based page reference. The model can miss or misread characters. |
| Read QR codes | One retained JPEG or single-frame PNG | Local decoding of up to eight QR regions. [Check the value against the marked source](#qr-exhibit-labels). |
| Find vehicle plates | One retained JPEG/PNG image | Geometric detection and a model reading of a prepared crop for each possible plate. Crops, source rectangles, preparation details and detection scores remain reviewable. This is a bounded heuristic for roughly horizontal rectangular plates with a central Latin text line; other shapes, scripts and layouts can be missed. |
| Transcribe recordings | [Supported WAV or AAC-in-M4A recording](original-previews.md#recordings), English input | Candidate text with source recording intervals and original-timeline chunk offsets. No speaker identity or diarization. |

Uploads queue applicable deterministic file checks. Configured model checks
also run when external services are on. Follow-up analysis and hosted search
use the exact saved extraction.
Verify uncertain material against the original.

## Check a BagIt delivery

Keep each supplied ZIP as a separate **Document** and record its source. An
owner or editor can choose **Analyze evidence → Check a BagIt delivery** and
select one original. Search in this picker and verification both run locally.
This manual check never retrieves remote files or treats package members as
new evidence. It is separate from [evidence packets](evidence.md#evidence-packets)
and [case transfer](cases.md#transfer-a-case). It cannot tell whether the
supplier listed every requested exhibit or authenticate the sender.

**Delivery details** records the reported source at processing time, ZIP
checksum and size, package root, BagIt version, supported algorithm and
Pandect validator version. Review differences first. Each entry links to the
retained ZIP and shows its relative path and manifest line when listed.
From an entry’s source link, use **Download original** to inspect the ZIP or
**Back to receipt** to return to that entry. The receipt’s **Details** shows
the expected and measured SHA-256 values where available.
**Download results** includes both the original UTF-8 manifest text (including
line endings) and the exact archive member names where present.

| Result | Meaning |
| --- | --- |
| Missing | Listed, with no file at that exact path. No received size is inferred. |
| Changed | The file is present but its bytes disagree with the listed checksum. |
| Unlisted | The delivery contains an extra payload file. A rename can produce both a missing file and an unlisted one. |
| Unchecked | Metadata outside the tag manifest, including the tag manifest itself. The measured digest alone establishes no match. |
| Verified | Every byte of this file was read and its SHA-256 matches its own manifest entry. |

Totals separate received payload and metadata sizes. Status counts span
both. A partial receipt flags discrepancies, an empty list, missing payload
directory, inconsistent `Payload-Oxum` count or `fetch.txt`. Without a tag
manifest, metadata remains unchecked even when all listed payload files
match. A count alone never verifies a file.

### Supported delivery profile

- One ZIP with the bag at the root or inside one folder. Use regular stored
  or deflated entries, ASCII or explicitly marked UTF-8 names and no encryption,
  descriptors, alternate paths, comments, ZIP64 extensions or links. Only
  timestamp and Unix UID/GID extra fields are accepted. Nested files stay opaque.
- The UTF-8 declaration in `bagit.txt`, `data/`, `manifest-sha256.txt` and an
  optional `tagmanifest-sha256.txt` follow the
  [BagIt manifest format](https://datatracker.ietf.org/doc/html/rfc8493#section-2.1.3).
  Use LF or CRLF, encode `%` as `%25` and list the payload manifest in any tag
  manifest. Other checksum algorithms, unsafe paths, duplicate entries and
  case or Unicode normalization collisions are rejected.
- Up to 16 MiB for the ZIP (or a lower analysis limit), 256 entries including
  directories, a 256 KiB central directory, 240 UTF-8 bytes per path, 16 MiB
  per file and 32 MiB expanded. Each declaration, manifest and `bag-info.txt`
  can occupy up to 128 KiB. Each manifest can list up to 256 files.

Malformed or unsupported inputs, resource limits and interrupted work produce
no receipt. Check **Processing** and use **Run again** to make a separate
attempt against the same original. Keep a corrected delivery as another
document. Archived, missing or changed originals withhold dependent receipts.
The check adds no extracted text, findings, hosted search material or Evidence
chat context. Coverage is limited to this delivery at the time of the check.
The receipt stays with the case under its ordinary retention rules. No
provider account, quota, fee or additional configuration is required.

The worker verifies the ZIP again before taking the case lock, allowing
45 seconds. Under the lock it rechecks the editor, active original and run
status before saving. **Retry eligible failed checks** compares the active
records and saved checksums before queueing. Workers check the bytes.

Opening, downloading or retrying a saved receipt uses one preview slot
and allows five seconds for one checksum pass. These requests never unpack
the ZIP. Each minute Pandect allows 36 receipt checks per account, 72 per
case and 144 per installation. If verification is busy, try again shortly.
After a rate limit, wait one minute. [Case import](cases.md#transfer-a-case)
recomputes the receipt against the delivered bytes.

The [synthetic controls](../document/tests/test_bagit.py) use two files.
In both versions, the [Library of Congress validator 1.9.0](https://pypi.org/project/bagit/1.9.0/)
in full mode, independent line-by-line reconciliation and Pandect found a
missing file, an extra file, a same-size CAD 420 to CAD 480 edit, a rename and
changed covered metadata on separate copies. The quick count passed the last
three changes. This measures those examples only. Pandect uses a bounded
in-memory reader so the worker never expands an untrusted ZIP onto disk.

## Native PDF statement rows

In **Analysis history** or **Processing**, open **Extract document text** and
select the page’s **statement rows**. Choose a value, field label, heading or
footnote to [see its position on the original page](original-previews.md#documents).
**Back to statement** returns to the selected value. A dash marks an empty or
unresolved cell. Check the page warnings before using a row. **Native page text**
retains the content-stream order used for search and text analysis.

Bank statements use two text-only heading sets. Each page has optional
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

On an activity line, **[Compare times](chronology.md#compare-times)** opens
a local review with a call start and an individual trip observation. Statement
dates remain unsequenced within their day. Totals and balances stay on the page.

To record a correction or reconciliation, **Mark important** on the saved
page and **Add note** with the line number and reference. Open **Notes** there
or under [Important items](cases.md#important-items) for dated decisions and
authors. Add a new note for a revision. Earlier entries stay on that exact
page result across reruns. They never change the statement or its extraction.

**Download results** keeps `transactions` on each checked page. Bank-only
runs use version 1. Runs with [app orders](#app-order-history) use version 2
for both kinds of rows. Entries follow `statement.rows` in order and identify
the line cell by its page object number. Above 1,000 retained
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
### App order history

Add an authorized order history PDF as a **Document**. To check a charge or
refund, select it and the bank statement for one **Extract document text** run.
Open **app order rows**, then **Compare** to inspect the other record. Select
any printed value to see its source. **Back to app orders** returns to it.
Record your decision in a dated note on the relevant Important page.

For an app order review, select up to eight documents totaling at most
16 MiB. When the first supported order page reveals an oversized selection,
the run stops. An unchanged retry would also exceed the limit, so choose
a smaller set in a new run. Include both the order history and relevant bank
entries. A charge in another run cannot trigger a comparison.

Pandect rechecks the contributing PDF checksums before publication, when
opening or downloading the review and on retry. A changed file withholds
the comparison. Check the original and start a new run with the intended
documents. Before showing or downloading the result, Pandect checks that
you still have case access and the same sources are still active.
Interactive rechecks share the [preview slots](original-previews.md)
and one five-second read deadline for the whole selection. Each minute
allows 36 checks per account, 72 per case and 144 per installation across
these requests. Checks that time out or detect changed bytes still count.
Wait a minute after a rate warning. If verification is
busy, try again shortly. A busy or limited check leaves the result hidden.

Extraction version 6 recognizes one text-only layout with the same position,
line and size limits as [statement rows](#native-pdf-statement-rows).
The heading **App order history** follows **Account:** and any **Period:**
label. The seven columns appear in this order.

| Line | Date | Service period | Order | Product | Event | Amount (CAD) |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | 2027-03-01 | 2027-03-01/2027-03-31 | AP-34 | Harbor Plus | Renewal | -8.50 |

Keep the original even if another layout yields only native text. Check
shared, masked or missing account labels on the page. A purchase, installation,
renewal or refund cannot establish who paid, who used the app, whether an
account was active or whether anyone met. [Removing an app can leave a
subscription in place](https://www.help.tinder.com/hc/en-us/articles/115003554466-Cancel-your-subscription).

- A service period gives the reported start and end dates. A renewal with a
  missing or invalid period needs review. An **Installation** can omit the
  amount. It never counts as a charge.
- A **Bundle of 2** expects two **Included item** rows for the same order and
  date on this page. Check missing, repeated or unclear items against the
  bill. Only the bill can match a charge. Pandect never fills in a missing
  product, allocates an amount to it or totals the rows.
- **Possible same payment** and **Possible same refund** link one order and
  one eligible bank row sharing the exact reference, signed nonzero amount,
  CAD or USD unit and date. Use the authorization date when printed, otherwise
  the posting date. Check both dates, the account and the parties. Multiple
  candidates get a warning instead of a chosen link. Missing links can also
  reflect different references or billing dates. Check before counting either
  record as another payment.

The [synthetic example](../document/tests/test_app_orders.py) places six
events in columns. Native text alone has no intact renewal line. Three of
the six rows link to bank records, covering the renewal, refund and incomplete
bill. The purchase, installation and individual item stay separate. These
counts apply only to the generated layout. Neither an [Apple purchase
history](https://support.apple.com/en-ca/118212) nor a [Google Play order
history](https://support.google.com/googleplay/answer/2850369?hl=en) is
guaranteed to use it.

#### Store access and retention

The local check needs no store login, token, provider request or per-row
fee. Existing [external services settings](cases.md#external-ai-and-hosted-search)
still govern hosted search and separate model checks on extracted text.
Keep only records authorized for the case, including in downloads and backups.

No portability API is enabled. Before considering one, reassess these limits
against the intended case use. Neither eligibility list below includes Canada.

| Question | [Apple Account Data Transfer](https://developer.apple.com/support/account-data-transfer-api/) | [Google Play portability](https://developers.google.com/data-portability/schema-reference/play) |
| --- | --- | --- |
| Region | EU, UK and Japan | Check the [eligible countries](https://support.google.com/accounts/answer/14452558?hl=en), including Switzerland and the UK. |
| Review | The Developer Program Account Holder requests access. Apple reviews the intended use. The user authorizes the transfer. | Obtain user authorization after disclosure and complete [app verification](https://developers.google.com/data-portability), including a security assessment when required. |
| Sharing | Verify permission for each recipient, including case collaborators and export recipients. Apple places responsibility for processing on the recipient. | [Limited Use](https://developers.google.com/data-portability/policy) restricts onward transfers. Human review needs documented, explicit consent for the specific data unless a listed exception applies. |
| Retention | Establish permitted storage periods and deletion procedures for originals and copies before collection. | Provide management and deletion instructions. Verify storage, access expiry and deletion for copies separately. |

A transfer authorization alone cannot establish permission for indefinite
case retention or sharing with every case member.

## Check file formats against DROID

When a scan has no preview, retain the supplier’s CSV as a Document. Choose
**Analyze evidence → Check file formats against DROID**. Select that one
`.csv` Document and one to eight other Documents or Images, up to 16 MiB
together. Owners and editors can run the comparison. Viewers can read a saved
result. Open a source to check its original or the cited CSV line and choose
**Back to comparison** to resume. This report stays in Processing and its
download. It creates no Findings, extracted passages or Evidence chat material.

### What the report can explain

A row needs a unique positive DROID ID, a File or Container entry, exact size
and a labelled SHA-256 or SHA-512 that occurs once on each side. Pandect checks
the retained SHA-256 before comparing like algorithms. Names can differ. A
DROID ID identifies a row within the report only. A matching name, path, size
or ID alone cannot establish a link. Repeated IDs, repeated checksums and
identical selected copies leave ambiguous rows. Other unbound rows include
folders, absent or malformed checksums, generic `HASH`, MD5 and SHA-1.
Originals without a verified row remain visible, even for a header-only CSV.

Read the DROID method, status, extension, mismatch flag, candidate names,
versions, MIME types and PRONOM identifiers (PUIDs) as supplier claims. The
comparison separates unfinished scans, unknowns, extension guesses, multiple
candidates and conflicts with a local JPEG, PNG or PDF reading. A claim for
one of those formats or the binary formats below also conflicts with a UTF-8
text reading. Text subtypes such as XML can agree with that reading. Pandect
never uses the report to select a decoder. It tries the existing image decode or
document check without preparing an image or rendering PDF pages. It skips
email structure. A successful check does not guarantee browser display.

For an unsupported format, one completed signature or container identification
with a name, PUID and a TIFF, GIF, BMP, WebP or ZIP MIME type can suggest why
a preview is missing. This deliberately small list covers formats outside both
preview profiles. A failed decode alone cannot distinguish damage from other
problems. A match cannot authenticate the supplier. A mismatch cannot
establish intent or safety. Names and bytes stay unchanged.

In the [generated comparison](../document/tests/test_droid.py), three of
four checks failed. DROID supplied a possible explanation for one, a TIFF
named `scan.jpg`. A JPEG with the same name decoded successfully. A truncated
JPEG and two competing identifications for a ZIP remained unresolved. This
tests the interpretation of supplied rows, without measuring identification
accuracy on real files.

### CSV profile and recovery

Use a UTF-8 CSV with the [default fields](https://github.com/digital-preservation/droid/blob/ed458a94d787a5f5b22ef435017f941a2ba511e9/droid-results/src/main/java/uk/gov/nationalarchives/droid/profile/WriterConstants.java#L52-L104),
a [labelled hash](https://github.com/digital-preservation/droid/blob/ed458a94d787a5f5b22ef435017f941a2ba511e9/droid-export/src/main/java/uk/gov/nationalarchives/droid/export/ExportTask.java#L258-L284)
and [one row per file](https://github.com/digital-preservation/droid/blob/ed458a94d787a5f5b22ef435017f941a2ba511e9/droid-results/src/main/java/uk/gov/nationalarchives/droid/profile/datawriter/ColumnBasedDataWriter.java#L132-L153).
A BOM is optional. The first set of format columns has no suffix. Further
sets use 1, 2 and 3. The standard export does not supply a signature-set
version. A supplier may append a final `SIGNATURE_VERSION` column as a
Pandect extension. Otherwise the version is unknown. The file modification
date cannot date the scan. Pandect neither runs DROID nor downloads a
[PRONOM](https://pronom.nationalarchives.gov.uk/about) signature set.

The report limit is 512 KiB, 128 single-line data rows, four candidates per
row and 160 printable characters per retained field. File paths and URIs are
discarded from the comparison and never opened. No archive or embedded file
is expanded. The picker and comparison work offline. The original CSV still
follows the case’s usual [intake and processing rules](analysis.md#retained-processing),
including separate extraction and configured services. Check those settings
before uploading a sensitive export.

Each [isolated parser](#resource-and-privacy-bounds) gets up to 20 seconds.
An unsupported CSV or parser timeout publishes no comparison. For an
incomplete export, retain the replacement separately and select it in a new
comparison. For an interrupted worker, [confirm it stopped](background-tasks.md#failure-inspection-and-recovery)
before retrying. Retry and publication recheck current permissions and the
selected bytes. Missing, changed or archived inputs withhold the result and
download.

The worker allows 45 seconds to verify the selected files again before
locking the case. It rechecks the editor’s access, active sources and run
status under that lock. **Retry eligible failed checks** compares active
records and saved checksums before queueing. Each worker checks the file
contents when it starts. [Case transfer](operations.md#case-transfer) repeats
the comparison against the packaged originals.

Opening or downloading a saved comparison and retrying it each allow five
seconds to verify the files. Each request uses a preview slot. Per minute,
Pandect allows 36 checks per account, 72 per case and 144 per installation.
If verification is busy, try again shortly. After a rate limit, wait one
minute.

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

### HEIC still trial

**Keep the original and defer HEIC metadata extraction.** A reviewer in
Canada wants to know which clock belongs to a 13 December 2026 photograph.
Two generated HEIC files decode to the same primary pixels and give the same
selected ExifTool JSON, including a `Main` time. Only one links that time to the
picture. A tag beside a primary item number is insufficient.

The [generated trial](../image/tests/heic_study.py) uses ten synthetic inputs.
It follows the local reader comparison in
[Assemblyline Characterize](https://github.com/CybercentreCanada/assemblyline-service-characterize#characterize-service)
without running that service. ExifTool 13.55 read the original bytes on stdin.
The [JSON options](https://github.com/exiftool/exiftool/blob/13.55/exiftool#L5746-L5755)
retain the tag name, family, group, document, copy, path and ID when present.
Grouping by location alone (`-G1`) returned only one of two same-group capture
times. Including the instance number retained both. The test keeps the tool's
values and checksum separate from the interpretation. It omits composite
tags and filesystem dates. The camera, software, orientation
and clocks are embedded claims. The selected tags yielded no GPS coordinates.

| Generated input | Reading and decision |
| --- | --- |
| Linked 64 × 64 still | Primary item 1. EXIF item 2 describes it. `ExifIFD:DateTimeOriginal` is `2026:12:13 17:56:00` and `OffsetTimeOriginal` is `-05:00`. The known link supports a candidate of 22:56 UTC. |
| Same data without the item reference | Replacing the `iref` box type with `free` leaves both payloads intact. No reader warning. libheif 1.23.7 exposes EXIF for the linked primary only. Withhold this time. |
| Missing offset or no metadata | The local 17:56 has no known zone. The next day's `IFD0:ModifyDate` has its own `+02:00`. The empty control has no capture tag at all. |
| Two claims on one item | EXIF reports 17:56 and XMP reports 18:07, both at −05:00. A separate pair of EXIF blocks gives 17:56 and 18:03 with different offsets. Keep both readings, including the duplicate instance. |
| Alpha channel with its own EXIF | Item 3 describes primary 1 (`Main`, 17:56 −05:00). Item 4 describes auxiliary 2 (`Doc1`, 18:03 +01:00). The alpha samples were not reviewed. No preferred time. |
| Two photographs | Item 3 is primary despite appearing second. Its 18:03 differs from item 1's 17:56. Neither a copy number nor file order identifies the primary. |
| Truncated or oversized | Removing 12 bytes leaves a readable time and three warnings. Withhold it. Reject 65,537 bytes before starting ExifTool. |

The linked file's SHA-256 is
`306e924c4291d62c470ce51b7f2df8ce4e53b31df214b7de92c986e63ec66faf`.
The unlinked file's is
`a396765ece8d2a2d24123212dc0b5a31f5ecb544eaa10b98ccbac7dead1d18b9`.
Recreate the trial on macOS with ExifTool 13.55 on the path. Use a private,
new output file. The encoder can produce different checksums on another build.

```sh
umask 077
trial=$(mktemp -d)
uv run --locked --with pillow-heif==1.9.0 python -B -m image.tests.heic_study > "$trial/readings.json"
```

Allow for the initial wheel download before running offline. The experiment
has no user file argument. ExifTool receives at most 64 KiB and must return
less than 64 KiB. Its sandbox denies network access, file writes and child
processes. Each read has a five-second timeout and a four-second CPU limit.
Nine fresh processes took 77–141 ms each on the test Mac for these small files.
A missing tool, sandbox failure or interrupted read stops the trial.
Discard incomplete output and run again. No device, network service,
API key, quota, remote retention or per-file fee is involved. Keep the report
private and remove it when finished. Only the generated file's contents can
supply metadata, with no independent verification of the clock or device.

Pandect retained and returned all ten originals unchanged. Its existing reader
reported unsupported input. No new reader runs on case evidence. The linked
example alone does not justify shipping and maintaining a separate parser.
Before reconsidering, require a bounded item inventory that proves each
association, isolates unsupported sequences, grids, gain maps and other
auxiliaries, and handles missing references on representative authorized
files. Review the exact packages and codec rights before distribution.
[ExifTool 13.55](https://github.com/exiftool/exiftool/blob/13.55/README#L158-L163)
states Perl Artistic or GPL terms. The test
[writer wheel](https://github.com/bigcat88/pillow_heif/blob/v1.9.0/LICENSES_bundled.txt)
lists GPLv2 and includes libheif, libde265 and x265. Neither tool is bundled
with Pandect.

## Web archives

Use the [offline WARC reader](original-previews.md#inspect-a-warc-response)
to inspect a selected response. **Extract document text** version 8 excludes
`.warc`, `.warc.gz` and `.wacz` files and recognizes raw WARC signatures
before decoding printable text or email. These inputs yield no new text
passages for analysis, search or export. Document titles and source metadata
remain available. Review any earlier saved results and indexes separately
before sharing them. This change preserves processing history.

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

## Find a file in email attachments

From **Case overview → Analyze evidence → Find a file in email attachments**,
select one nonempty Document, Image or Audio file up to 4 MiB and one to
eight `.eml` Documents in this case. An `.eml` Document always counts as an
email. The source list shows the role and original filename beside each
choice. The combined originals must fit within 16 MiB or the lower configured
analysis limit. The source picker searches locally even when related search
is enabled.

Open the saved run to check each result. The email link opens the
[cited inventory entry](original-previews.md#documents). Part numbers follow
the original MIME structure, so two files called `receipt.csv` in the same
email have separate citations. The other link opens the retained file.
**Details** includes both original checksums, the parser version and the
decoded digest when available. Review the reported name, type, encoding and
decoded size alongside the outcome.

- **Matching attachment** means that the decoded byte count and SHA-256 agree
  with the verified file. A rename does not affect the comparison.
- **Different attachment** means that the bytes differ, even if the names agree.
- **Part withheld** gives the reason for skipping an entry. A damaged encoding,
  conflicting headers or a missing name can prevent a comparison.
  **Email withheld** means the message could not be inspected. The run shows
  partial coverage and counts both kinds of omission. **No attachment listed**
  means the inventory has no entry outside the selected message body.

The [isolated parser](#resource-and-privacy-bounds) checks named, single-part
attachments with an explicit type, attachment disposition and Base64 transfer
encoding. It accepts a standalone part or a direct child of a
`multipart/mixed` message. It allows line wrapping at up to 76 characters
and checks the alphabet and canonical padding. It withholds empty payloads,
parts over 4 MiB decoded, alternate bodies, nested parts and forwarded
messages. Multiple file extensions are flagged and direction controls
appear as escapes. The original preserves the reported headers. The
[email structure limits](#email-extraction) also apply here.

The worker allows 45 seconds to verify all the selected originals again
before locking the case. It rechecks the editor’s access, active sources
and run status before saving one result. A timeout or interruption leaves
no partial list of matches. **Run again** retains the earlier attempt.
**Retry eligible failed checks** verifies active sources and saved checksums
before queueing. Workers check file contents when they start. [Case
transfer](operations.md#case-transfer) verifies comparisons against the
packaged originals.

Opening or downloading a saved comparison and retrying it each allow five
seconds to check all file contents. Each request uses a preview slot. The
limits per minute are 36 checks per account, 72 per case and 144 per
installation. If a check is busy, try again shortly. After a rate limit,
wait one minute. Changed, archived or unavailable sources block review.
The comparison does not open attachment content, publish files,
send results to hosted search or Evidence chat, or start further analysis.
The saved report stays out of the search index, including after a case
transfer. The installation's
[private media storage](local-analysis.md) still supplies the originals.

In the [synthetic receipt check](../document/tests/test_email_attachments.py),
the same bytes matched as `receipt.csv` and `scan-7.csv`. Changing the amount
produced two differences. The damaged fifth email had no attachment digest.
Separate acquisitions remain visible. Matching bytes cannot establish
authorship, authenticity, who copied a file, or independent corroboration.

## Compare event notices

Use **Case overview → Analyze evidence → Compare event notices** to check an
organizer’s original program against a revised listing. Save each permitted
[public post excerpt](evidence.md#public-profiles-and-posts) with its source
URL, collection time and publication time when known. Owners and editors can
choose two active excerpts. Viewers can inspect the saved report.

Supply the contents of one [Event JSON-LD](https://schema.org/Event) object per
excerpt, up to 32,768 characters across both. Keep the original spelling and
spacing. Omit HTML wrappers. The local reader accepts a schema.org `@context`
(HTTP or HTTPS with an optional trailing slash), `@type` of `Event` and a
nonempty `name`. It also reads `@id`, `eventStatus`, `organizer`, `location`,
`previousStartDate`, `startDate` and `endDate`. Use single strings up to 1,024
characters. An organizer or location object can supply a single `name`.
Dates can be calendar dates or ISO timestamps with a T separator, optionally
with seconds, up to six fractional digits and an offset or Z. The reader
leaves event times as supplied, including missing offsets.

**Notice A** and **Notice B** identify the selections. Open a title beside a
value to see the quoted text, including any JSON escapes. For a missing field
the link opens the whole excerpt. Publication and collection links open the
original intake details. The display timezone applies to these two dates.
Only distinct recorded publication times that precede or equal collection
can order an update. A missing or tied time, conflicting identity fields or
a different previous start can leave the change unresolved. Two timestamps
with offsets compare by instant. Two times without offsets compare as written
on the clock. Comparing a date against a timestamp, or a time with an offset
against one without it, leaves the change unresolved.

For example, a Friday start can still appear in a
[postponement or cancellation](https://developers.google.com/search/docs/appearance/structured-data/event).
Check the status and any previous start before relying on a Saturday revision.
Matching fields can come from syndication. A listing, booking and attendance
each need their own support. The report creates no automatic event link or
attendance finding.

The isolated reader rejects duplicate keys, graphs, lists of events and
unsupported values in the compared fields. It ignores other properties, treats
markup as text and fetches no pages, contexts or assets. One unreadable excerpt
leaves a partial report. Both unreadable excerpts give an unsupported result.
Keep any corrected material as a separate capture and start a new comparison.
[Recovery](analysis.md#inspecting-run-results) uses the same originals and
intake dates. Case transfer rebuilds the reported fields and summary from
both available originals with the same isolated parser. A mismatch stops the
transfer. If the parser is unavailable, restore it before retrying. Missing
originals remain identified as unavailable and the report stays withheld.

No key, paid feed or model is required. The picker and comparison stay local.
The comparison report stays out of hosted search and Evidence chat. The case’s
usual intake and indexing settings still apply to the original excerpts.
Ticketing feeds are deferred. They add no verified earlier version in this
example, and retaining a provider’s history would need separate rights.

## Compare flight itineraries

Use **Analyze evidence → Compare flight itineraries** to check a reported
reschedule against an earlier confirmation. Choose two to eight original
`.eml` Documents you have permission to use, up to 16 MiB combined or the
lower installation limit. Protect passenger names and booking references,
including in downloaded reports. The picker searches locally. This check
needs no provider, credential or fee. It makes no airline inquiry.

Version 1 accepts one generated layout per selected message body. The first
line is `Flight itinerary`. Each remaining field has its own line, for
example `Departure: 2027-06-01T20:30:00-04:00`. The labels are **Booking
reference**, **Status** (Confirmed, Amended or Cancelled), **Traveler**,
**Leg** (`1 of 2`, up to 12), **Airline**, **Flight**, **From**, **To**,
**Departure** and **Arrival**. Supply a single leg per message. Use ISO dates
and times with minutes, optional seconds and a numeric offset or `Z`.
The original spelling stays visible. An unresolved zone or invalid time can
show a wording difference but cannot establish a shift in time.

The [email reader](#email-extraction) selects one body, preferring plain
text. HTML line numbers refer to the decoded text after conversion, with
no styling or visibility checks. A label opens the [original email](original-previews.md#documents)
at its Date header or numbered part and line. The limit is 128 decoded
lines and 256 characters per field. Check coverage for missing, repeated
or invalid fields, discarded lines, skipped MIME parts and unsupported
messages. The original preserves alternate bodies and attachments.

In the selected HTML body only, Pandect also checks one inline
`application/ld+json` script of up to 32,768 characters. It reads literal
paths from a [FlightReservation](https://developers.google.com/workspace/gmail/markup/reference/flight-reservation)
with a schema.org context and one `Flight`. Check the path and value in
the reader. Conflicting markup appears alongside the wording. Offsets that
describe the same instant can differ. The reader recognizes the confirmed
and cancelled [reservation statuses](https://schema.org/ReservationStatusType).
Other fields are skipped. Ambiguous or malformed blocks cannot replace
missing wording. Scripts, images, links and contexts remain inert.

Review each revision. Ordering uses the reported Date headers only when
all are distinct and match the supported form, such as
`Sat, 01 May 2027 16:00:00 +0000`. The weekday and seconds are optional.
A weekday must agree with the date. A numeric offset is required. Unknown
(`-0000`), repeated or invalid offsets leave the order unresolved. Then the
report keeps the selection order and withholds directional comparisons. Changes refer
to the previous message with the same literal booking reference, traveler,
airline and leg. Shared references with differing names or airlines and
inconsistent leg totals require separate review. Missing legs refer only to
this selection. Check traveler associations yourself. No person is linked.
A booking, change or cancellation alone establishes neither payment nor
boarding nor arrival.

The worker saves the report with its sources and checksums. It creates no
searchable findings or report index. After interruption, retry against
the same originals. Restore archived inputs before opening the report.
If a file has changed, check storage before retrying. Existing reports
stay available with external services off. [Case import](cases.md) rechecks
the report against the verified originals.

The worker allows 45 seconds for a final check of all selected files.
It then locks the case and rechecks the editor, active originals and run
status before saving the report. **Retry eligible failed checks** checks
active records and saved checksums when scheduling. Each worker verifies
the file contents.

Opening or downloading a saved report and retrying it each use one
preview slot and allow five seconds to verify the selected emails.
Per minute, Pandect allows 36 checks per account, 72 per case and 144
per installation. If a check is busy, try again shortly. After a rate
limit, wait one minute.

In the [generated comparison](../document/tests/test_travel.py), ordinary
email previews showed the 18:20 confirmation, 20:30 amendment and subsequent
cancellation. The comparison also exposed the earlier 18:20 still embedded
in the amendment and flagged the missing second leg. This removes a manual
markup check on that example. Other airline and hotel layouts remain
deferred pending a comparable benefit on authorized examples.

## Check email references

From **Analyze evidence → Check email references**, choose 1–16 retained
`.eml` documents. One entry groups each exact referenced ID. Open the cited
line to see the header and compare every original claiming that ID. **Download
results** includes the selected headers, line ranges, source IDs and SHA-256
checksums. Non-ASCII bytes and nulls in unsupported fields appear as escapes.

Following [RFC 5322 §3.6.4](https://datatracker.ietf.org/doc/html/rfc5322#section-3.6.4),
**In-Reply-To** names one or more claimed parents. **References** supplies
thread context only. Version 1 accepts angle-bracketed ASCII dot-atom IDs up
to 254 bytes with folding whitespace. Case and punctuation matter. Subjects,
quoted text, attachments, comments and obsolete ID forms supply no matches.
The isolated reader checks the top 64 KiB header block and up to eight ID
fields, each at most 1,024 bytes with up to 16 IDs. Repeated or malformed
fields, missing Message-ID and exceeded limits leave coverage incomplete.

Separate acquisitions with matching SHA-256 remain separate. Conflicting
claims and direct parent cycles stay open. In the [seven-message example](../document/tests/test_reference_checks.py),
two replies cite one missing ID, another finds one candidate and another
finds two different claimants. Missing from this selection says nothing about
deletion, sender identity or the contents of a missing message.

Open a gap, **Mark important** and add a dated note to record your review.
**Add emails and recheck** starts a new selection with the earlier sources
checked. Add the later export and open the candidate’s **Message-ID** before
revisiting the note. This leaves the earlier selection, method version and
review intact. No follow-up closes automatically.

## Check report exhibits

From **Analyze evidence → Check report exhibits**, assign one PDF report and
its IPED inventory. Confirm which list belongs to this report and whether
**Bookmark** or **Marcador** identifies exhibits. Enter physical row numbers
separated by commas to restrict the comparison. Row 1 contains the headings.
Leave the field blank to check the whole inventory.

Version 1 checks up to 128 explicit references in native text from one
unencrypted PDF within the [document limits](#resource-and-privacy-bounds).
Use a single uppercase Latin letter or number 1–999, such as **Exhibit B**
or **Exhibit 12**. The inventory may omit the word Exhibit. Open the page
and each cited row. Duplicate or compound labels, scans and missing pages or
rows need review. In the generated test, the report cites A, B and C. The
selected rows contain A and two entries for C. B remains missing even with
a B elsewhere. C stays ambiguous.

The supported CSV follows the [IPED FileList exporter](https://github.com/sepinf-inc/IPED/blob/1d3117ec2219effa8beffc9690328bf98046854b/iped-engine/src/main/java/iped/engine/task/ExportCSVTask.java#L103-L208)
at `1d3117ec` and its [English](https://github.com/sepinf-inc/IPED/blob/1d3117ec2219effa8beffc9690328bf98046854b/iped-app/resources/localization/iped-engine-messages.properties)
and [Brazilian Portuguese](https://github.com/sepinf-inc/IPED/blob/1d3117ec2219effa8beffc9690328bf98046854b/iped-app/resources/localization/iped-engine-messages_pt_BR.properties)
headers. Use UTF-8, up to 256 KiB, 128 rows and 1,024 characters per cell.
The [reader](../document/iped_parser.py) requires all 15 quoted fields in
order with a comma in English or semicolon in Portuguese. It retains the
export checksum, selected row, exhibit field, name, size, MD5, SHA1, path
and TrackId when present. Links, formulas and paths remain inert. The method
ignores times, extension, category and deletion or carving flags. This export
has no SHA-256 field. The tests use generated rows for these two profiles.

Choose up to 16 original documents, images or audio files. Pandect computes
SHA-256 locally for each acquisition. A name or a matching MD5 or SHA-1 can
suggest a candidate after a rename. Reported size or digest disagreements
and different candidate bytes flag conflicts. When two supplied files are
identical but disagree with the row, the result shows both observations. Paths and tracking IDs cannot
verify bytes. A row without a usable comparison stays unchecked. No file
match means no candidate among the files chosen for this run.

If you have a known original for one row, choose **Reference file for one
row** and enter its row number. **Verified identical bytes** means another
supplied file matches that original byte for byte. The link between the
original and that row depends on your review. This check cannot validate a
package or establish a chain of custody.

Both checks run locally on active same-case originals, up to 16 MiB together
or the lower configured analysis limit. No provider, key, download or model
is needed. Results remain in case analysis history, outside search and
Evidence Chat. **Run again** retries the exact inputs. Restore archived files
and check permissions and storage if results are withheld. A busy verification
can be retried shortly. For a rate limit, wait one minute. Interactive
inspection, download and retry share a five-second checksum deadline per
selection and fixed minute limits of 36 requests per account, 72 per case
and 144 per installation. The worker allows 45 seconds to verify the original
bytes again before publication, then rechecks case access and active sources.
Important lists show saved labels without rehashing the full selection.
After a file or format limit, start a new check with a
smaller or supported selection. [Case transfer](operations.md#case-transfer)
verifies saved results against the packaged originals.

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

### Invoice revision study

**Defer a revision viewer and signature report import.** In the
[generated trial](../document/tests/test_pdf_revisions.py) for
[#392](https://github.com/aaronspindler/pandect/issues/392), B, D and E all
read CAD 480. Only B preserved the complete CAD 420 file A. C was a separate
edit of A. E retained D, a fresh export. The ten comparisons found no evidence
for B → C or B → D. A rewrite, absent predecessor or ambiguous acquisition
leaves the history unresolved.

All five were separate originals. These are the one-page fixtures on Python
3.14.9 and pypdf 7.4.2. Offsets count bytes from zero. Regenerate checksums
when changing the writer or compression library.

| File | Page 1 CAD | Bytes | Last xref | SHA-256 |
| --- | ---: | ---: | ---: | --- |
| A | 420 | 648 | 453 | `0b612fae80647f9d9356412b4fc57a3ce3af9fb3cf794ab4d8d1c9e9eb40d978` |
| B | 480 | 934 | 759 | `9254c1067c7de6825e7b6ef4f06e5f9b34d31692d615e9e6180f1e05bfd6cba5` |
| C | 450 | 934 | 759 | `fdbb42eaffa964b6359ce77e44a9cf9fb762cc83079da5a4966212090ee1e18d` |
| D | 480 | 648 | 453 | `19811b5bc9ea024ec22f5f298c8e801d4620f7e0c9997a968bfdd1d722135e5e` |
| E | 480 | 901 | 714 | `628b83b6c183307598af3ab2aba94efbc8499c9abd435171dcfa20ccb1fa5501` |

- **A → B and A → C.** Each prefix ends at byte 648, exclusive. Each new
  cross-reference stream points back to 453 through `/Prev` and locates the
  replacement of page 1's content stream, object 5, at 648. The amounts change
  to 480 and 450 respectively.
- **D → E.** The same boundary and earlier offset occur in *different* bytes.
  Only the document information dictionary, object 1, was replaced. The
  fixture adds a title. A control changed object 5 with extra whitespace and
  kept the same native text. Unchanged wording alone cannot establish a
  metadata-only edit.
- **Second update.** After another title update to B, strict pypdf extraction
  returned CAD 420 while the page image from pypdfium2 5.16.0 matched B and D
  byte for byte. Both readers reported success. Check the cited page against
  native text and leave disagreements unresolved. This control falls outside
  the supported pair trial.

| Review of the five files | Correct links | Incorrect | Missed | Review work |
| --- | ---: | ---: | ---: | --- |
| Compare PDF text alone | 0 | 0 | 3 | Ten saved comparisons, seven changes and three shared passages. The method makes no structural claims. |
| Treat equal wording as a link | 1 | 2 | 2 | Reviewing just B/D, B/E and D/E misses both branches. |
| Manual byte checks | 3 | 0 | 0 | Ten pair checks plus inspection of the three matching prefixes and earlier offsets. |
| Isolated trial | 3 | 0 | 0 | Select the originals once and review three structural links together with page 1 of each pair. |

The manual baseline reproduces the inspection steps in code. These counts
measure work on the fixtures. No human review time or case accuracy was
measured. A structural relationship establishes neither author, circulation
order, edit time nor intent.

The [test-only reader](../document/tests/pdf_revisions.py) checks a pair
before expanding to five files and ten pairs. It accepts the generated
single-page LF layout, a classic table with up to 15 objects and at most one
incremental replacement with a Flate cross-reference stream. It checks table
offsets, entry bytes, exact prefix, end markers and backward pointer. Encrypted
files, ambiguous boundaries, extra updates, broken references and resource
failures stop the comparison. It never recovers earlier exhibits. The limit is
512 KiB per PDF with the [standard process limits](#resource-and-privacy-bounds).
Archive, source changes and access loss prevent publication in the comparison
worker trial. A permitted explicit retry uses the same selection and publishes
once.

#### Reported outcome and byte coverage

One separately retained XML original accompanies one selected PDF. These
are generated fields from the
[DSS ETSI report schema](https://github.com/esig/dss/blob/83af6c8bab2ea6882ed4901d5cdcb6893b53c8f7/specs-validation-report/src/main/resources/xsd/TS119102-2-v141.xsd)
and [example](https://github.com/esig/dss/blob/83af6c8bab2ea6882ed4901d5cdcb6893b53c8f7/dss-cookbook/src/main/asciidoc/_samples/etsi-validation-report-example.xml#L86-L140).
No validation service runs. Paths below start at
`/ValidationReport/SignatureValidationReport` in
`http://uri.etsi.org/19102/v1.4.1#`. The `ds` prefix denotes
`http://www.w3.org/2000/09/xmldsig#`.

| Observation | XML field |
| --- | --- |
| Validation time | `ValidationTimeInfo/ValidationTime` |
| Named policy | `ValidationConstraintsEvaluationReport/SignatureValidationPolicy/PolicyName` |
| Reported status | `SignatureValidationStatus/MainIndication` |
| Document digest | `SignersDocument/DigestAlgAndValue/ds:DigestMethod/@Algorithm` and sibling `ds:DigestValue` |
| Reported ranges | `SignatureAttributes/ByteRange` and `SignatureAttributes/MessageDigest[@Signed='true']/Digest` |

For A, report `f4c49fc05c78cdaaf2962f6d35ea1578d05f1d9d7358d3df204a760c15fcb6de`
names *Fixture policy*, gives `2026-03-02T12:30:00Z` and reports
`urn:etsi:019102:mainindication:total-passed`. Its SHA-256 matches A alone.
B and D receive no status. An indeterminate indication stays indeterminate
even when the bytes match.

In DSS the [signer's document can refer to a preceding revision](https://github.com/esig/dss/blob/83af6c8bab2ea6882ed4901d5cdcb6893b53c8f7/dss-pades/src/main/java/eu/europa/esig/dss/pades/PAdESUtils.java#L102-L110).
The separate range control uses a synthetic placeholder, a declared
`0 340 374 250` range and a fixed SHA-256 comparison against the two runs
[0, 340) and [374, 624). It checks the PDF field, excluded contents and file
end. Changing the excluded bytes preserves this match. This establishes
coverage of just those bytes. Mixed scopes and absent or ambiguous bindings
remain unresolved. The trial authenticates neither report nor signature and
cannot establish authorship or truth.

XML is limited to 16 KiB, 128 elements and one signature report. The UTF-8
profile rejects DTDs, entity declarations and external retrieval. The study
adds no runtime settings or uploads. Run `make check` with
`TEST_ARGS='--noinput document.tests.test_pdf_revisions'` in a
[disposable environment](validation.md#local-checks). Before proceeding,
qualify independent writers, explain the two-reader disagreement and test
genuine, authorized reports with known coverage.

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
within the decoded value. Version 2 uses the same CVE and phone rules as
version 6 of **Extract identifiers and dates**. **Download results** keeps the
exact value, QR symbology, original checksum and normalized rectangle.
QR results stay out of hosted search and Evidence chat.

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

### Review a saved image pair

Open an image and choose **Saved comparisons**. Each page checks up to five
recent pairs involving this exact image and file digest. The other image can
be outside your gallery filter. Follow its title and result to compare both
sources. **Back to saved comparisons** restores the selected entry. **Back to
images** returns to the filtered thumbnail. No extra queue or provider call
is needed. The list includes inconclusive checks even when they produced no
catalogue finding. Reviewed [sighting groups](analysis.md#sighting-groups)
have their own readings and decisions.

Read the reason and point coverage alongside overlap. Overlap estimates how
much of the smaller aligned image falls inside the other. Point coverage
measures how widely the supporting points are spread on each side. Neither
is a probability. Open either title to check the unmarked original at full
detail. **Back to comparison** restores the pair.

Owners and editors can accept, reject or leave a current **Possible visual
reuse** suggestion unresolved. The review records who, when and which
result and item they saw. Check a competing decision before saving again.
Viewers can inspect all decisions. The latest equivalent successful run
starts with no decision. Earlier methods and superseded runs keep their
history. Byte matches and inconclusive checks have no reuse decision.

The list requires current case access, active source records, matching
retained checksums and available original files. A missing or changed
source can leave a gap on a page. Hidden catalogue entries stay out of the
list and cannot receive new reuse decisions. Catalogue visibility does not
erase authorized result history. Preview reads verify original bytes.
Pandect checks access again after reading storage. Each version 2 pair
needs two distinct originals and both stored digests in source order.
An exact byte match requires the same digest on both sides. A reuse
suggestion needs two oriented regions. Each plate outline must match its
exact saved reading, source and region. Pandect checks the decision and
regions after loading any other groups that share the observation.

**Download results** retains the original analysis without review decisions.
A [private case transfer](cases.md#transfer-a-case) includes the originals,
analysis and attributed reviews. It is not a masked disclosure.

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

### Reopening and aligning images in generated trials

In [the saved-pair trial](https://github.com/aaronspindler/pandect/issues/236),
the small crop from `trials("circles", 1003)` had 99 consistent point pairs,
100% overlap and point coverage of 5.46% and 35.48%. The shared banner had
519 pairs and 100% overlap, but only 6.67% coverage on each image. It stayed
inconclusive. Keep the reason and both outlines next to the source links.

Opening two known originals separately and returning to Images took four
link activations. Opening the first, its saved list, the pair and both
return links took five. This route adds a step but shows both exact regions
and the original measurements together, even if the filter excludes the
other file. Each source round trip adds two activations. The browser checks
include a keyboard return to page two after saving a decision with scripts
enabled and disabled.

#### Generated payment forms

The [offline study](../image/tests/form_scans.py) uses only generated
fixtures. To open a local review sheet with the project environment set up,
run the following from the repository root.

```sh
mkdir -p data/validation
DJANGO_SETTINGS_MODULE=config.tests.settings uv run --locked --env-file .env \
  python -m image.tests.form_scans > data/validation/form-scan-study.html
```

Try **Total**, **Date** and **Approval**. Use the arrow keys on **View** to
alternate manually between scans or compare both side by side. Each field
uses the same region viewer as photo comparisons. Inspect the source bounds,
file checksums, landmark pairs, transform and independent error. Both
unmarked originals are one link away. No timer or external service runs.

The trial borrows the idea of matched control points from
[Hootenanny](https://github.com/ngageoint/hootenanny/blob/master/docs/algorithms/RubberSheeting.asciidoc).
For a known revision of this 760 × 860 layout, measure four printed squares
in separate corner windows outside every field. Fit one affine map from A
to B using the first three centres. Check the fourth in B pixels before
sampling a display copy. Withhold it for a different declared revision,
a missing or ambiguous corner, a clipped field or error above two pixels.
This fixture limit is smaller than the decimal mark. Moving the fourth
corner by (9, 12) produced 15 pixels of error despite an exact three-point
fit. No field contributes to the fit.

Across a 2.5° rotation, a shear and trimmed margins, compare a changed copy
and an unchanged control for each. The changed copy shifts the decimal one
digit left and checks the approval box. The date stays the same. A fixed
window flagged a field at 32 pixels switching between dark (below 64)
and light (above 191) in either direction.

| Pixel check on 18 fields | Missed changes out of 6 | False alarms out of 12 |
| --- | ---: | ---: |
| Same windows at original size | 0 | 12 |
| Same windows after alignment | 0 | 0 |

These counts measure a pixel rule, not human performance with zoom.
Starting with both totals visible, two field changes show all three pairs.
Opening each original at actual size and returning takes six activations
plus any panning. A further unchanged date shifted by four pixels within
its box triggered a false alarm even with zero corner error. Good corner
agreement cannot rule out local print variation.

**Defer case alignment.** The study provides no case upload, index, overlay
export or new retained result. It uses known revisions and generated marks.
Before handling sensitive images, test representative layouts and human
misses, false alarms and effort against ordinary zoom. Check masking on
both crops, surrounding pixels, source links and every export. Appearance
alone cannot establish alteration or intent.

## Invoice archive study

**Defer a SIARD importer** for [#402](https://github.com/aaronspindler/pandect/issues/402).
A search of public issues and pull requests on 29 December 2026 found no
independent request for a specific version or a SIARD-only delivery.
For tracing an invoice, request separate tables in export order and a dated
dictionary specifying the schema, column order, text identifiers, null marker,
keys, relationships, counts and omissions. Keep each original and checksum.
A flattened sheet that drops the company or changes `0007` to `7` loses
information needed to check the match.

### Which payments cite company A’s invoice 0007?

The [generated deliveries](../document/tests/siard_study.py) describe a
fictional Swiss ledger for November 2026, archived on 1 December. Both use
the same rows. The [SIARD 2.2 format](https://siard.dilcis.eu/SIARD_2-2/format/2021-08-31/SIARD_2-2.pdf)
records table and key declarations in metadata and stores rows separately.
Our CSV control uses two UTF-8 files with headers, `\N` for null and an
independently specified dictionary. Both map payment `(account, ref)` to
`Ledger.Invoices (company, number)` as exact text.

| Reading | Correct pairs | Missed | Mistaken |
| --- | ---: | ---: | ---: |
| Declared foreign key | 4 | 0 | 0 |
| CSV with dictionary | 4 | 0 | 0 |
| Proposed number alone | 4 | 0 | 6 |

The [answer key](../document/tests/test_siard.py) counts physical rows.
Invoice row 1 links to payment rows 1, 2 and 6. Rows 1 and 6 repeat exactly.
Both positions remain citable, without deciding whether funds moved twice.
Payment 3 belongs to company B. Row 4 has a null account and row 5 an
unknown reference. Invoice row 3 has no match here.
That absence says nothing about its balance.

The study reads all three invoice and six payment rows in Ledger. It skips
one declared Legacy invoice, payment memos and the external copy referenced
in invoice row 1, cell `c4`. It never fetches that file. Open a pair to check
the file, one-based record after the CSV header or XML row, and column.
Expand the proposed join to see the six extra pairs. Collapse to discard it.
The inventory shows file hashes, keys and declared and read counts.

Run the offline review from the checkout with the locked environment.

```sh
mkdir -p data
uv run --locked python -m document.tests.siard_study > data/invoice-study.html
```

Open `data/invoice-study.html` locally. The module takes no case or file input.
In 11 alternating Chromium runs per delivery after warm-up, nine Enter presses
opened a delivery, invoice 1 and its three payment rows, returning after each
row. Median scripted time was 13.1 ms for SIARD and 12.8 ms for CSV.
This excludes loading, preparation and human reading time. Neither method
showed a review advantage on this fixture.

### Limits and recovery

The [isolated study reader](../document/tests/siard_archive.py) accepts only
the generated profile. It caps the archive at 192 KiB, 16 entries, 64 KiB
each and 256 KiB expanded. It bounds XML at 12 levels and 1,024 elements
per file, 64 rows per selected table and 64 characters per selected value.
It uses the [standard parser timeout](#resource-and-privacy-bounds), rejects
unexpected paths, declarations and unsupported versions, and never executes
SQL, extracts files to disk or resolves schemas or objects. Missing tables,
mismatched counts and ambiguous keys withhold the comparison. A verified
empty table is distinct. Rerun explicitly after interruption. The scope test
rechecks active evidence and edit access before returning. There is no saved
result, new job, provider, fee or configuration.

The repeatable fixture uses small test schemas. Separately, the generated
metadata was checked offline against the
[publisher’s metadata XSD](https://github.com/DILCISBoard/SIARD/blob/master/schema/metadata.xsd)
(version 2.2.1.7). This checks one example. It cannot establish conformance
across exporters, real account activity or rights to process a supplied archive.
Revisit with a permitted versioned sample if the custodian cannot supply a
key-preserving export, or if it misses documented links. Recheck time with
investigators before taking on version, encoding and external-object support.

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
