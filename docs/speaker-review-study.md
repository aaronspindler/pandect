# Reviewing speaker turns and voice references

**Defer both features.** A pitch comparison missed short turns and gave
one label to two voices speaking together. It selected the wrong
reference in both deliberately similar pitch tests. Use
the [recording reader](original-previews.md#review-a-recording) to check
the original at each transcript timestamp. A transcript or a list of call
participants cannot establish who spoke.

## Finding the opening voice's next turn

The [anonymous turn trial](https://github.com/aaronspindler/pandect/issues/120)
assumed at most two voices. Compare each passage to the opening on that recording.
Label the opening A. For a pitch ratio (higher divided by lower) ≤1.15
use A, for ≥1.30 use B, otherwise leave the label unknown. Withhold labels
on intersecting transcript intervals. Count a change only when adjacent
passages have different known labels. Each recording has six passages.

| Synthetic recording | Correct labels after opening | Changes found | Missed changes | Seconds using timestamps → A first |
| --- | ---: | ---: | ---: | ---: |
| One voice | 4/5 | 0 of 0 | 0 | 1.10 → 1.10 |
| Alternating voices | 4/5 | 3 of 5 | 2 | 2.30 → 1.10 |
| Alternating with noise | 4/5 | 3 of 5 | 2 | 2.30 → 1.10 |
| Alternating with overlap | 2/5 | 1 of 5 | 4 | 2.30 → 2.30 |

All remaining labels were withheld, including the 200 ms turn in every
recording. No false changes were flagged on the single voice. After hearing
the opening, play subsequent transcript passages in order or play A passages
first. If none reaches the target, replay in order. Stop at the target's
end. These are seconds of audio at 1×, assuming perfect recognition and
instant seeks. No investigator was timed.

The overlap flag depended entirely on supplied times. Two passages intersected
from 29.90 to 30.500125 s. Merging their timestamps hid the overlap and
assigned B to the blend. Moving only the fourth start time 0.5 s earlier
on the clean recording created a false overlap at 30.40–30.500125 s and
reduced detected changes to one of five.

## Which supplied reference should I listen to first?

The [reference trial](https://github.com/aaronspindler/pandect/issues/129)
used separate recordings of two synthetic voices and different sentences
in one questioned recording. Each interval kept its recording ID and
checksum. The trial used no turn labels. For each interval
try both references, then remove the matching one. Select the lowest pitch
ratio if ≤1.15 and any runner-up ratio is at least 1.05 times as large.
Return no match above 1.15 and abstain on ties or insufficient audio.

| Questioned intervals | Matching reference supplied | Matching reference absent |
| --- | --- | --- |
| Original, filtered, noisy (two each) | 6 correct | 6 no match |
| 1.2× and 0.8× speed (two each) | 4 missed, no match | 4 no match |
| Short and faint (two each) | 4 abstentions | 4 abstentions |

There were no false selections in these 28 trials. The two references
were far apart at 185 and 104 Hz. In a separate stress test chosen after
seeing those pitches, changing playback speed to 0.6× and 1.8× respectively
moved each questioned voice near the other reference. **Both selected the
wrong reference**, with and without the matching one present. Two noise-only
intervals also lacked usable pitch. Two known mixtures were excluded by
design.

For the 14 present trials, playing the suggested reference first reduced
reference plays from 21 to 18 against a fixed order. Assume the listener
always recognizes the correct reference and otherwise continues in the
original order. Each absent trial had just one alternative, so no reordering
was possible. Reviewing all contrary examples saves no plays.

<details>
<summary>Reproduce the synthetic tests</summary>

- Use the installed macOS 27.2.1 `say` voices at 165 words per minute in
  mono signed 16-bit 16 kHz WAV. Render in order with Samantha, Fred,
  Samantha and Fred. Use one sentence per clip. Trim to the
  first and last samples at ≥1% of absolute peak.
  Scale peaks to 15000 and round once after mixing.
  1. Bring the green folder.
  2. The bus will be here soon.
  3. Check the time again.
  4. I can see the blue train.
- In 37 s of zeroes place clips 1, 2, 3, 4, 3, 2 at 2, 12, 29.4, 30.9,
  33 and 35 s. Keep only 200 ms of the fifth clip. For one voice alternate
  1 and 3 throughout. For overlap move the fourth clip to 29.9 s. For noise
  add Gaussian samples with standard deviation 1800 and NumPy `default_rng(120)`.
- Use all of clips 1 and 2 as references (0–1.132875 s and 0–1.1971875 s).
  In 62 s of zeroes start clips 3 and 4 at 2 and 4 s, then every 6 s in
  this order. Use original audio, a fourth-order Butterworth bandpass
  (300–3400 Hz), Gaussian noise as above with seed 129, faster, slower,
  first 200 ms, peak 6, mixtures, noise alone and the stress test. Use
  linear interpolation for speed changes. For mixtures sum through the
  shorter length, delaying the added clip by 150 ms in the second mix.
- Require 0.6 s of audio. Subtract the mean in each non-overlapping 40 ms
  frame. Keep frames with root mean square amplitude ≥100 and maximum
  autocorrelation at lags 54–213 samples ≥50% of zero-lag energy. Use the
  median of 16000 divided by each winning lag across at least ten frames.
- On Apple silicon, Python 3.14.9, NumPy 2.5.4 and SciPy 1.18.1 scored all
  variants in a median of 115 ms over five runs after decoding and reference
  preparation. [Pandect's audio preparation](analysis-extraction.md#other-extraction-anchors)
  at `a7826850` preserved the WAV samples. Split synthetic timings across
  30 s chunks and rejoin using known clip IDs. All 96 [link](../audio/navigation.py)
  round trips retained sample bounds, including starts at 29.4 and 30.9 s.
  Truncated input failed. This checks offsets given known boundaries.
  Automatic boundary recovery and cross-chunk label continuity remain untested.

</details>

## When to reconsider

Follow the [analysis roadmap](evidence-analysis-roadmap.md) and
[#61](https://github.com/aaronspindler/pandect/issues/61). Time reviewers
on authorized, independently labelled recordings. Require less work without
additional missed replies or misleading attributions. Test similar voices,
natural variation, imitation, microphones, channels, overlap and larger
absent-reference groups. Two reused synthetic voices cannot estimate human
error rates or identity probabilities. Preserve prior versions and source
intervals, disclose unknowns and gaps, and recheck access to every same-case
reference. Keep anonymous labels local to one recording and result.
