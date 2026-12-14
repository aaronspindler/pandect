# Finding alarms and speech in a recording

**Defer both additions** to the [recording reader](original-previews.md#review-a-recording).
The [alarm cue](https://github.com/aaronspindler/pandect/issues/108) missed
three of six examples. The [speech cue](https://github.com/aaronspindler/pandect/issues/119)
reduced listening in this synthetic trial but missed the quietest phrase and
often selected music. Keep **Skip quiet sections** off when faint detail matters.

## Listening time

Two searches used the same 120-second recording without a transcript. Where
is the first alarm pattern (29.40–30.40 s)? Where does someone say
“Bring the green folder” (59.40–60.53 s)? The table gives seconds of audio at
1×. The last two columns repeat the search for each labelled passage in turn,
giving each equal weight. Dashes mark searches outside a cue's purpose.

| Listening strategy | Whole first pass | First alarm | Green folder | Mean for 6 alarms | Mean for 10 speech passages |
| --- | ---: | ---: | ---: | ---: | ---: |
| From the beginning | 120.00 | 30.40 | 60.53 | 69.80 | 55.60 |
| Skip quiet sections | 60.20 | 15.40 | 36.03 | 38.38 | 39.14 |
| Sharp rises in peak level | 31.00 | 11.50 | 91.53 | 47.08 | 47.33 |
| Waveform peaks and sharp rises | 58.58 | 16.28 | 119.11 | 54.63 | 47.03 |
| Trial alarm cue | 15.00 | 4.50 | — | 50.65 | — |
| Trial speech cue | 37.66 | — | 21.67 | — | 26.90 |

Play intervals in time order through the end of the first complete target.
If any part is missing, finish the pass and replay from zero through the
target with skipping off. This assumes perfect recognition of a complete
passage. It excludes seeking, judging cues and processing. No investigator
was timed and the test cannot establish audibility or real-world accuracy.

The [timeline](../audio/timeline.py) at `a7826850` returned 16 skippable
ranges, 15 sharp rises and 512 waveform bars. For quiet skipping use the
[measured boundaries](analysis-extraction.md#other-extraction-anchors)
including the 0.2 s retained at each edge. For the simulated waveform search
include the 108 bars at least 20% of full scale, each spanning 1/512 of the
display. For bars, rises and trial cues add 0.5 s before and 1.5 s after
each interval, then merge overlaps. The player labels only measured signals
in **Audio markers**.

## What the cues missed

- **Alarms.** Three of five cues matched whole targets. The other two were
  similar alerts at 13 and 81 s. The method missed a higher pitch, a tone
  over speech and a faint tone. Peak markers alone reached four complete
  targets, waveform plus markers five and quiet skipping all six. Alarm
  and distractor labels describe the roles assigned in the trial. Similar
  sounds can come from different sources.
- **Speech.** Of 21 raw cues, 12 covered only music. Three passages were
  complete, six partial and one absent. Adding context joined the cues into
  nine windows covering nine complete passages, including overlapping speech.
  The omitted passage at 51.00–52.24 s also fell within one of the 16 quiet
  skips (47.20–53.80 s). Finding it with replay took 89.90 s using speech
  cues and 112.44 s with quiet skipping, versus 52.24 s from the beginning.

## How to repeat the trial

Use mono 16 kHz signed 16-bit PCM WAV. Process 30-second chunks in consecutive
20 ms frames, retaining original sample offsets. Use squared magnitudes of
the real FFT without windowing or weighting. Measure root mean square
amplitude (RMS) in sample units.

- Flag a tone at RMS ≥64 with ≥55% of power in 950–1050 Hz. Require three
  consecutive tone runs and both intervening gaps each to last 160–240 ms.
- Flag activity at RMS ≥16 with ≥60% in 100–3500 Hz and no bin above 70%.
  Join hits across gaps up to 240 ms. Require at least five hits per group.
  Leave other sounds unknown.

<details>
<summary>Generate the recording</summary>

Start with zeroes. Sum these signals and round once to the nearest sample
value. Times are seconds from the beginning. Levels are peak sample units.

- Generate three 200 ms sine pulses 400 ms apart at 1 kHz and level 12000
  starting at 29.4, 45, 63, 75.8, 91.6 and 108. Change the frequency at 63
  to 1150 Hz. Set levels at 45 and 75.8 to 8500 and at 91.6 to 60. Add
  distractors at level 10000 with the same spacing. Use one pulse at 4,
  two at 23 and triples at 13 (1050 Hz) and 81 (950 Hz). Add a single
  sample of 20000 at 84.
- Add independent Gaussian noise with standard deviation 900 using NumPy
  `default_rng(108)` in order over 17–20, 44–47, 54–58, 68–72, 88–91 and
  112–116. At 9, 34 and 96 play 440, 554, 659 and 880 Hz twice in sequence.
  Use 400 ms sine notes with a half-amplitude second harmonic, multiplying
  each sum by 8000 and a Hann window.
- Render the four lines below offline with macOS `say` at 165 words per
  minute to mono 16 kHz WAV. Trim each to its first and last samples at
  ≥1% of absolute peak. Scale each to 15000 except where specified. Merge
  overlapping spans when scoring. Labels cover inserted audio including
  internal pauses.

| Voice | Line | Start times |
| --- | --- | --- |
| Samantha | Bring the green folder. | 59.4 (level 120) |
| Fred | The bus will be here soon. | 8, 41, 75.6 |
| Samantha | Check the time again. | 21.4, 40.5, 69.5, 97 |
| Fred | I can see the blue train. | 32, 51 (level 6), 89.4 |

The generated WAV had SHA-256
`d3e8220c84bb9148101364db7bd9daad8e34c93bd331d57a1502efba6aa0bd8c`.
Voice versions can change the samples.

</details>

On Apple silicon with macOS 27.2.1, Python 3.14.9 and NumPy 2.5.4, median
wall times across five runs were 295 ms for isolated timeline preparation
and 5.7 ms for both in-process cues together. Only the former includes
process startup. The probe accepted only this WAV profile and length
(3,840,044 bytes). Removing one sample failed the last chunk (90–120 s)
and returned no candidates. Seven-second chunks, 30-second chunks and
one continuous pass gave identical intervals. All 26 cues round-tripped
through [recording links](../audio/navigation.py) for both standalone and
call audio with the same sample bounds, including the alarm across 30 s.

## When to reconsider

Under [#61](https://github.com/aaronspindler/pandect/issues/61), compare
timed investigator searches on authorized, independently labelled recordings,
including absent targets. Require less time including replay and false leads,
with no additional missed alarms or faint speech. Test varied devices, music,
overlap and supported codecs. Keep uncertain and failed intervals playable,
show gaps explicitly and preserve seek and citation priority. A cue can
suggest where to listen. It cannot establish a cause, person, place or
absence of relevant sound.
