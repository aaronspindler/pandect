# Face review qualification

**Defer detection, anonymous grouping [#109](https://github.com/aaronspindler/pandect/issues/109)
and supplied-reference comparison [#110](https://github.com/aaronspindler/pandect/issues/110).**
An investigator checking repeat appearances across selected stills can inspect
[Images](original-previews.md#images), zoom, download each original and return
to the filtered gallery. That supports manual inspection. It cannot reopen a
pair of face regions or record competing groups. No reduction in review work
has been demonstrated. The [registered vision operations](../core/analysis/operations.py)
read text, plates and screenshots. None provides an approved face method.

## What the source links preserve

Local PostgreSQL check at `a7826850f312`, with Pillow 13.0.0 and OpenCV 5.1.0.
Generate 11 white 2560 × 1280 RGB JPEGs at quality 90. Use black rectangles
with exclusive right and bottom edges. No photos, people or provider calls.

| Diagram | Observed result |
| --- | --- |
| Blank | No dark components. |
| 16 × 16 square at (160,160) | One component. Withhold for size. |
| Box A with columns 240–399 erased | Two fragments from one box. Withhold for 50% coverage. |
| A (160,160,480,400) and B (1760,640,2240,1040), once per EXIF orientation 1–8 | 16/16 boxes aligned exactly after transforming normalized corners. Only 2/16 aligned if copied unchanged. |

Label eight-connected components below gray 128. For the probe only, withhold
known boxes under 64 pixels on either side or below 80% dark fill. Compare
[marked regions](../image/previews.py) rounded to [oriented preview](../image/parsers.py)
pixels against component bounds. These controls test geometry. They establish
no face detection or quality thresholds.

For orientation 6, substitute the two known boxes and JPEG crops for the
[plate operation](../image/analysis/plates.py) in the test worker. Both finding
links opened the right source. Both marked previews mapped back to the exact
unrotated boxes. All 11 downloads matched the supplied bytes.

- Both [private crops](../core/analysis/output_views.py) returned the expected
  bytes with private, no-store responses for owner, editor and viewer. Both
  returned 404 for an outsider, a revoked viewer, a wrong case accessible to
  the same user, a stale input checksum and an archived source. Restoration
  recovered both. Corrupting one crop blocked only that crop.
- Flipping the original's last bit without changing its recorded hash blocked
  a fresh preview (422). Both intact crops and result JSON still returned 200.
  [Input resolution](../core/analysis/source_resolution.py) checks the recorded
  hash and file availability. Require verified source bytes before relying on
  a region and preserve the coordinate space, dimensions and transformation.

## Conditions for reconsideration

No independently attributed set or compatible method was available. All
error and abstention counts below remain **unmeasured**.

- **Detection** needs held-out, authorized stills with independently boxed
  appearances. Count missed, extra and duplicate boxes per condition, including
  empty and crowded frames. Reject wrong-source links and require abstention
  on unusable, blurred or occluded regions.
- **Grouping** needs independent same-person and different-person pairs.
  Count false joins per different pair, splits per same pair, missed appearances
  and ungrouped regions separately. Preserve competing reviews and allow no group.
- **Reference review** can proceed independently of grouping once regions
  qualify. Open one questioned region beside a small, explicitly chosen
  same-case set. Retain each reference's region, version, eligibility and
  verified or reported attribution. Count false leads on unrelated, lookalike
  and match-absent sets, misses on match-present sets and abstentions on each.
  Require no candidate on inadequate inputs and allow no match on usable ones.

Set error and coverage limits before testing each condition. Require less
review time than manual inspection including corrections. Preserve disagreements
and originals. Never infer identity probabilities, name or merge people, or
compare across cases. Apply [retained processing](analysis.md#retained-processing)
and [case controls](cases.md#external-ai-and-hosted-search) before any trial.
