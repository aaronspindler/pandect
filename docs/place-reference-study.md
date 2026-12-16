# Can window spacing identify a useful place reference?

**Defer [#128](https://github.com/aaronspindler/pandect/issues/128).** Adding
window spacing to [recorded metadata](analysis-extraction.md#reviewing-image-metadata-and-ocr)
found 3 of 9 supplied matches, the same as metadata alone, and increased
the pairs to inspect from 4 to 13.
Even exact spacing suggested A for [Q07](#synthetic-sources), a different
facade with its door on the opposite side.

Which same-case photo deserves a closer look? Use
[Images](original-previews.md#images) to compare originals, dates and GPS
claims. Spacing describes the cited regions. It cannot establish a building,
address, coordinates or presence. The study searched only supplied references.

## Results

Nine queries depicted a supplied facade. Three depicted others. Among the
nine, either a wrong lead or no lead counts as a miss.

| Rule | Correct / 9 | Missed / 9 | Wrong / 12 | No lead / 12 | No lead when absent / 3 | Pairs to inspect |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Metadata | 3 | 6 | 1 | 8 | 3 | 4 |
| Spacing | 3 | 6 | 2 | 7 | 2 | 10 |
| Combined | 3 | 6 | 1 | 8 | 2 | 13 |

Count each distinct pair flagged by a rule once, including ties, old
references and conflicts. We did not time review or region selection. The
combined rule recovered untagged Q02 and withheld Q10's misleading tag.
It also lost Q11's correct GPS lead after renovation. Abstaining on Q08
avoided a generic lookalike.

## Synthetic sources

The local `synthetic-window-spacing-v1` probe generated 18 PNGs in one
simulated case on 13 December 2026. Each source below had a distinct
SHA-256 checked by Pandect's
[metadata operation](../image/analysis/metadata.py) v4 at `a7826850f312`
(Pillow 13.0.0). No case records, external images or providers were used.

Draw black windows on white 256 × 128 RGB images. Centres start at x = 48
and advance by the listed pixel gaps. Each window spans x ± 4 and y = 32–79
inclusive. Add a grey door 17 pixels wide across rows 96–127. Its centre
moves from x = 32 to 224 in steps of 24 for A–F, Q07, Q08 and Q09 in order.
Queries of known facades keep their reference door.

For every original use x = 32–223 and y = 24–87 inclusive. On row 56
take the centres of contiguous runs with red below 128. Require four runs.
Compare the three ordered gaps with each reference, allowing at most
3 pixels difference per gap. Q04 and Q12 lack a fourth window, leaving
60 of 72 pairs measurable.

References A–F have these gaps in order. A = (32,72,40), B = (65,30,49),
C and D = (48,48,48), E = (24,48,72), F = (72,48,24). A–D and F date
from 1–4 and 6 May 2026 respectively. E has only a supplied year, 2014,
and no EXIF capture time. Q01–Q12 date from 1–12 June 2026 in order.
Set EXIF DateTimeOriginal to noon UTC with OffsetTimeOriginal for each
full date. Give each reference its own dummy GPS pair and reuse it where
shown. A dash means absent or no lead. Expected references are preset labels.

| Source | Expected | Gaps in pixels | GPS | Spacing options | Combined lead |
| --- | --- | --- | --- | --- | --- |
| Q01 | A | 32,72,40 | A | A | A |
| Q02 | B | 67,30,47 | — | B | B |
| Q03 | C | 48,48,48 | — | C, D | — |
| Q04 | A | 32,72 | — | — | — |
| Q05 | B | 70,24,50 | — | — | — |
| Q06 | E | 24,48,72 | — | E (2014) | — |
| Q07 | — | 32,72,40 | — | A | A |
| Q08 | — | 48,48,48 | — | C, D | — |
| Q09 | — | 54,63,27 | — | — | — |
| Q10 | A | 32,72,40 | B | A | — |
| Q11, renovated | F | 65,30,49 | F | B | — |
| Q12 | B | 65,30 | B | — | B |

For the [#72](https://github.com/aaronspindler/pandect/issues/72) baseline,
compare decoded GPS pairs for exact equality. This is a study rule for
unverified claims. Each rule needs a single matching reference with a known
calendar day. This conservative choice keeps E visible without inventing a
date or assuming the facade survived. Combine by taking the sole lead or
agreement and withholding conflicts. Requiring exact gaps reduced combined
correct leads to 2/9. Allowing 6 pixels recovered Q05 for 4/9. Both settings
still suggested A for Q07.

## When to reconsider

These constructed examples assume aligned, equally scaled regions. They
cannot estimate field accuracy under perspective, occlusion, lighting or
compression changes. Reconsider only if a recurring comparison need and
independently labelled, permitted photos show more correct leads and less
review time than metadata, without increasing wrong leads. Test absent
places, renovations, uncertain dates and unsupported inputs separately.

Before use, follow [#61](https://github.com/aaronspindler/pandect/issues/61)
and [retained processing](analysis.md#retained-processing). Link both
original regions, dates, origins, versions and conflicts. Preserve review
history separately. Verify [case access](cases.md#investigator-workflow)
and exact inputs through submission, execution, publication, reading and
export. Test revocation, stale and partial inputs, bounded retries and
[worker recovery](background-tasks.md#adding-a-future-task).

External viewing and licence decisions belong to
[#295](https://github.com/aaronspindler/pandect/issues/295). Keep restricted
imagery out of fixtures, records and exports. Any future transfer needs
review of the exact destination and minimum payload, with
[external services and air-gap checks](cases.md#external-ai-and-hosted-search)
before each attempt.
