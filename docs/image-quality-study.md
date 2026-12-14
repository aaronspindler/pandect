# Which receipt image should I inspect first?

**Defer the near-white pixel warning.** To check the first digit of the Pencils
price, zoom in on it in [Images](original-previews.md#images), check
[decoded dimensions](analysis-extraction.md#reviewing-image-metadata-and-ocr) and use
**Download original** for full detail. In 128 synthetic comparisons the warning
resolved two ties and corrected no wrong choices. Giving it priority reversed
16 correct choices. Neither a warning nor its absence establishes exposure,
editing, authenticity or forgery.

## What the warning missed

The study flagged originals with at least half their decoded pixels at 250–255
in Pillow grayscale (`L`). The untouched
[generated receipt](../image/tests/testing.py) had 622,529 such pixels out of 630,000.
Centering it on dark gray changed the denominator to 2,520,000 and cleared the
warning without changing any price pixels. Replacing `$3.50` with `$8.50` left
both decisions unchanged.

The warning caught 10 of 16 losses of digit contrast. It missed both prices on
gray with blur, a blank price or a blank first digit. The 16 examples with
preserved contrast produced eight false alarms, two each for the base, JPEG,
resize and underline conditions.

## Choosing between two originals

For each price, pair each of eight passing examples with each of eight failing
ones. To approximate manual review, prefer contrast across the price in the
[preview](../image/previews.py), then larger decoded pixel area from
[image metadata](../image/analysis/metadata.py). The warning favors an unflagged
image. A tie leaves both for inspection.

| Preference order | Preserved digit contrast | Lost contrast | Tie |
| --- | ---: | ---: | ---: |
| Warning alone | 40 | 24 | 64 |
| Preview then area | 102 | 12 | 14 |
| Preview then area then warning | 104 | 12 | 12 |
| Warning then preview then area | 88 | 28 | 12 |

All 12 errors with the reader proxy involved a missing digit with the rest of
the price visible. Both resolved ties favored the half-size image on gray over
a full-size white receipt missing that digit. The 32 examples reuse one layout
and have 28 distinct file hashes. Human accuracy and review time remain
untested.

## Reproduction

Use Pillow 13.0.0 and libjpeg-turbo 3.2.0. Coordinates start at zero and boxes
exclude right and bottom edges. Start with `printed_layout("receipt")` at
1,050 × 600. For the alternate price, clear (565, 145, 652, 176) to white and draw
`$8.50` at (565, 140) with the fixture font and ink. Use each receipt alone and
at (525, 300) on a 2,100 × 1,200 RGB canvas of gray 64. Offset receipt
coordinates accordingly.

Test each base unchanged and with seven independent changes. Use JPEG quality
18, half-size Lanczos, a gray 180 underline at (70, 90, 280, 96), 99% blend
toward white, white over the price box, white over (585, 145, 604, 176), and
Gaussian blur radius 4. Save as RGB PNG except for JPEG.

- To test the **original digit**, sample grayscale at x = 589, 594, 599 on row
  157, flooring scaled coordinates. For 3 expect paper, paper, ink. For 8
  expect ink, paper, ink. Pass if the darkest expected paper exceeds the
  brightest expected ink by at least 80 levels.
- For the **reader proxy**, scale the price box to the
  [JPEG preview](../image/parsers.py) and round each edge. Prefer a spread of at
  least 80 between sorted grayscale samples at indices `floor(0.9 × n)` and
  `floor(0.1 × n)` for n pixels. These thresholds are study choices.

The local study required complete metadata for a checksum-verified RGB
original. It abstained on all eight controls including non-image bytes,
malformed JPEG, animated PNG, partial multi-picture JPEG, transparent RGBA,
stale checksum, missing file and declared size over 16 MiB.

Reconsider only if blinded reviewers on varied, authorized receipts make fewer
wrong first choices than with Images alone without more unresolved choices or
longer review. Use
[bounded local processing](analysis-extraction.md#resource-and-privacy-bounds), retain source
IDs, SHA-256, pixel counts, method version, settings and coverage, and recheck
[case access](cases.md#investigator-workflow) and source versions at
submission, execution, publication, read and export. Keep any enhancement as a
separately attributed derivative.
