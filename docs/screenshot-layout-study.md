# Reading an activity screenshot

**Keep [page OCR](analysis-extraction.md#visible-structure-in-images) and
check the [original pixels](original-previews.md#images).** Does `08:45`
belong to **Resumed** or **Finished**? Two synthetic screens gave identical
OCR lines. Word boxes linked the time to **Resumed** on one and left it
unresolved on the other. We used local Tesseract in place of the configured
vision model and counted one original check per screen for either approach.

## Results

Counts show exact pairs over unambiguous reference pairs. The boxes column
also requires a verified region for each word.

| Screen | Page text | Boxes | Review |
| --- | ---: | ---: | --- |
| Full | 5/5 | 5/5 | Reading across or down reverses Paused and Resumed. Retain both orders. |
| Top cropped | 4/4 | 4/4 | Heading and Duration missing. Leave `00:36` unlabelled. |
| Unfamiliar list | 5/5 | 0/5 | Unsupported. Fall back to the original. |
| Final value absent | 3/4 | 4/4 | `08:45` sits under Resumed. |
| Same value between columns | 3/3 | 3/3 | Both rules withheld the ambiguous pair. |
| Blurred final value | 4/5 | 4/5 | Text paired Finished with a misread `19:05`. Boxes withheld it. |

On the 640 × 476 crop, **Resumed** occupied `(67,295,207,321)` and `08:45`
occupied `(65,357,149,381)` in original pixels, top left to exclusive bottom
right. Spoofable screen labels establish no app identity, native record or
event chronology.

## Reproduce the local study

1. On a white 640 × 640 RGB PNG, use Pillow 13.0.0, `load_default(size=34)`
   and `#121212`. Draw SyncLog at (64,28), Duration at (64,116), Started and
   Paused at x = 64 and 360, y = 284, then Resumed and Finished at y = 452.
   Put `00:36 08:14 08:30 08:45 09:05` respectively 60 pixels below each label.
2. Separately remove the top 164 pixels, put labels and values side by side
   at x = 64 and 360 on rows y = 116, 212, 308, 404, 500, or omit `09:05`
   with `08:45` at x = 64 or 212. Blur the full image’s (350,502,500,566)
   rectangle with Gaussian radius 2.4 for the last test.
3. Feed each [OCR v7](../image/analysis/ai.py) JPEG to local Tesseract 5.5.4
   (`-l eng --psm 6 tsv`, English data SHA-256 prefix `7d4322bd2a77`).
   Both rules use the same words, five labels and `[0-9]{2}:[0-9]{2}` pattern.
   Pair by position on successive equal-length lines or take a single
   label and value on one line.
4. Independently match unique label and value boxes with left edges within
   12 pixels and tops 40–72 pixels apart, value below. Require two matched
   labels 280–312 pixels apart horizontally and within 12 vertically.
   Score each box against Pillow `textbbox` at intersection over union ≥ 0.5.
   Keep original and JPEG hashes, normalized boxes, raw words and scores.
   Unmatched fields remain incomplete. Scores below 80 flag the field and
   page, including a separate injected 79 on the correctly read `09:05`.

The blur was selected from 11 radii spanning 1.5–3. The misread scored 67.29
and missed alignment by just one pixel. Geometry cannot clear OCR uncertainty.
Pandect’s [vision client](../core/analysis/gateway.py) returns text and a
partial flag. Neither pairing rule ships.

## Decision for [#118](https://github.com/aaronspindler/pandect/issues/118)

Boxes supplied 20 correct pairs to verify and left six unresolved. The text
rule supplied 25 pairs, one wrong. Reviewer time and configured-model
accuracy remain unknown. Reconsider if blinded review of independent,
authorized screens including crops, rescaling, rotation and lookalikes is
faster with fallback and no increase in wrong pairs. Require verified anchors and
[#61 safeguards](https://github.com/aaronspindler/pandect/issues/61) for case
access, versioned results, bounded recovery and external transfers.
[Message imports](analysis-communications.md#message-screenshot-imports) and
[document layouts](https://github.com/aaronspindler/pandect/issues/111)
remain separate.
