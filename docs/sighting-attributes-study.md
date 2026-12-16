# Finding a red car panel in gate photos

**Keep ordinary [Images browsing](original-previews.md#images).** When a plate
is unreadable, which gate photos deserve a closer look for a red car body
panel? Putting red patches first brought more relevant photos onto the first
page. Even the setting tuned to find every target missed eight of 28 under
dimmer lighting. This [#116](https://github.com/aaronspindler/pandect/issues/116)
study adds no color filter, ranking or automatic links.

## Review cost and errors

Count one thumbnail inspected per photo, assuming perfect recognition of the
drawn targets. This measures exposure to relevant photos. Human errors, time
and clicks remain unmeasured. [Images](../core/evidence/collection.py) shows
25 per page, newest additions first. Compare that order with moving flagged
photos first, preserving order within both groups. After the first-page
comparison, count the cost of stopping at the end of each shortlist.

| Order | Targets on page one, median (range) | Photos inspected | Targets missed / 28 | False leads / 72 | Correct panel boxes / 28 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Images, full scan | 6 (4–11) | 100 | 0 | — | — |
| Base | 12 (12–13) | 24 | 16 | 12 | 8 |
| Wide | 15 (13–18) | 40 | 4 | 16 | 20 |
| Small | 16 (13–19) | 44 | 0 | 16 | 24 |

Base missed shade, glare, fence and distance. Wide missed distance. Small
lowered the area cutoff after seeing those misses. Halving each RGB channel
(round down) then lost the shaded and glare examples even with Small. On
the 72 photos without a target, signs and orange cars triggered all three
settings. Wide and Small also flagged four red bins. Repeating the scan on
the [gallery's JPEG thumbnails](../image/parsers.py) dropped the bin flags
but recovered no missed targets. Ruling out a sighting still requires
checking the unflagged photos.

A useful photo can have a misleading mark. All three settings marked the
panel in G00 at `[20,122,116,146]`. In G05 they ignored that same panel and
marked a larger sign at `[18,36,138,64]`, just as in G08 where the car was
blue. This happened at all four car positions.

## Repeating the comparison

Use 100 synthetic 320 × 200 RGB PNGs G00–G99 in one simulated case. Repeat
these 25 scenes at panel left edges 20, 76, 132 and 188, in that order.
Start panels at y = 122, size 96 × 24, with blue or gray surroundings.

- 00–06 show red (206,34,38), a 64 × 16 version, shade (94,18,17), glare
  (232,184,184), a central 16-pixel fence post, a red panel plus a larger
  red sign, and a distant 32 × 8 panel respectively.
- 07–11 show a red sign (96 × 24), larger sign (120 × 28), bin (40 × 40),
  two lights (8 × 6 each) or an orange panel (225,145,15). Keep signs and
  bins separate from cars. 12–24 show blue cars without red.

Scan each entire image locally with OpenCV 5.1.0. For `red-patch-v1` use
minimum R, minimum R − max(G,B), minimum connected pixels and minimum
width/height of (120,60,800,2) for Base, (70,35,300,1) for Wide and
(70,35,200,1) for Small. Cap width/height at six. Choose the largest
eight-connected qualifying patch by pixel count, breaking ties top then
left. Otherwise leave the photo unresolved. Retain the source ID, SHA-256,
method, setting and [normalized rectangle](../core/parser_contract.py).
Examples above use pixel edges with right and bottom excluded. Count a
correct box at intersection over union ≥ 0.5 with any prelabelled visible
panel fragment. Sort ASCII IDs by ascending SHA-256 to simulate upload order
and try all 100 cyclic starts. These reuse the same drawings.

## When to reconsider

Test an optional sort on authorized, independently labelled photo sets with
varied cameras, lighting, occlusion and target-free batches. Freeze the rule
first. Require less investigator time and fewer inspections at equal or better
coverage, without more mistaken selections. Keep every original reachable
and show uncertain and contrary regions together. Follow the
[shared requirements](https://github.com/aaronspindler/pandect/issues/61)
for case access and retained results. [Sighting groups](analysis.md#sighting-groups)
remain a separate review. Color establishes neither identity, ownership nor
a shared event.
