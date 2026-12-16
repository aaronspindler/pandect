# Signature appearance study

**Defer [#125](https://github.com/aaronspindler/pandect/issues/125).** Which
supplied specimen, if any, merits a closer look beside a questioned mark?
On generated strokes, pixel overlap returned candidates for all 16 resampled
copies and missed 15 of 16 marks with larger changes. Inspect both
[original pages](original-previews.md#documents).
Appearance cannot establish identity, authorship or authenticity.
[OCR](analysis-extraction.md#visible-structure-in-images) reads characters.
[Writing profiles](analysis-communications.md#descriptive-writing-profiles)
describe language use. Neither contributed to this offline experiment.

## Outcomes

Each row repeats 16 queries with one and three references per shape family.
Counts show **candidate / none / insufficient**. None means no family
cleared the threshold. Insufficient withholds judgment. For variants with
their family present, both count as misses and every candidate picked the
right family. A copy can resemble a reference without providing independent
support.

| Page 2 column and query | One specimen per family | Three per family |
| --- | ---: | ---: |
| 0 Mild variation | 13 / 3 / 0 | 16 / 0 / 0 |
| 1 Larger variation | 1 / 15 / 0 | 1 / 15 / 0 |
| 2 Exact copy | 0 / 0 / 16 | 0 / 0 / 16 |
| 3 Copy via 64 × 32 | 16 / 0 / 0 | 16 / 0 / 0 |
| 4 Mild via 64 × 32 | 12 / 4 / 0 | 16 / 0 / 0 |
| 5 Mild via 16 × 8 | 0 / 7 / 9 | 0 / 7 / 9 |
| 6 Unrelated | 0 / 16 / 0 | 0 / 16 / 0 |
| 7 Blank | 0 / 0 / 16 | 0 / 0 / 16 |
| 0 Mild with its family omitted | 0 / 16 / 0 | 1 / 15 / 0 |

Adding references introduced a false match when the right family was absent.
With three specimens, page 2 box `[0,320,128,384]` selected page 1 box
`[256,256,384,320]` at 0.586 overlap. The omitted references were in page 1
row 5 (zero-based).

## Reproduce the comparison

1. Use Python 3.14.9 and Pillow 13.0.0. For family `i`, seed `random.Random`
   with `125 + i` (subtract one for odd `i < 8`). Draw eight `randint(16,47)`
   heights. For those odd families, move the fifth height by +10 if below
   32, otherwise −10. For specimen `j`, use `Random(1000 + 10*i + j)`
   to add one `randint(-d,d)` per height, with `d=7` for j=4 and 2 otherwise.
   On white 128 × 64 grayscale, draw a black `ImageDraw.line` of width 5
   through these heights at x=8,24,…,120.
2. Place families 0–15 in rows of two white 1024 × 1024 sheets. Page 1
   columns 0–2 hold j=0–2. Use column 0 alone or all three. Page 2 follows
   the table with mild j=3, larger j=4, copies of j=0 and unrelated j=3
   from family i+16. Simulate scans by shrinking with BOX and restoring
   with BILINEAR. Embed each sheet as one full-page 8-bit DeviceGray image
   on a 512 × 512 point PDF page. Use the local
   [document preview](../document/parsers.py) with pypdfium2 5.15.2.
3. Crop each supplied box from the rendered JPEG. For zero-based column c
   and row r, use `[128c,64r,128(c+1),64(r+1)]` from the top left, excluding
   right and bottom edges. Ink pixels have grayscale below 128. Take the
   best ink intersection over union per family, without realignment. Return
   insufficient for fewer than 150 query ink pixels or an identical mask.
   A best score below 0.55 gives none. Otherwise require a lead of at least
   0.05 over the runner-up or return insufficient.

In a synthetic PostgreSQL case, both private page links reproduced all 176
crop checksums. Recomputing with exact fractions agreed on 288 decisions.
The original download matched byte for byte. Outsiders and revoked viewers
could open neither page. A changed checksum blocked rendering.

## Conditions for reconsideration

The generator supplied all regions and labels. Reused shapes and simulated
scans leave detection accuracy, natural variation, physical scan effects and
error rates on human signatures unknown. The cutoffs are uncalibrated.
Require authorized specimens independently attributed across sessions.
Hold out signers and copy lineages, include lookalikes and absent references,
and set acceptable false leads, misses and abstentions before testing.
Compare review time and errors against manual inspection.

For a future trial, recheck [case access](cases.md#investigator-workflow)
and exact inputs at submission, execution, publication, read and export.
Use bounded, recoverable [processing](analysis.md#retained-processing). Keep
separate links to both originals, exact boxes, attribution records, checksums,
method versions, alternatives and reviewer decisions. Keep the comparison local.
