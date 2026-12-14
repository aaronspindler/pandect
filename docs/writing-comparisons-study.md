# Writing comparisons under changes of context

**Defer anonymous grouping** ([#123](https://github.com/aaronspindler/pandect/issues/123)).
Two false pairs survived reshuffling when no counterpart existed. Review
[profiles and original passages](analysis-communications.md#descriptive-writing-profiles)
directly. A saving in reading time remains unproven.

The separate [supervised writing study](confirmed-writers-study.md)
tested known writers ([#124](https://github.com/aaronspindler/pandect/issues/124)).
The [v4 benchmark](conversation-writer-ranking-benchmark.md#all-available-candidate-writers)
reported 5 correct leads with the account present and 0 false leads with it
absent for NUS SMS, versus 0 and 2 for PhotoBook (48 attempts per condition
each). Those labels identify accounts or participants. The offline controls
below identify four formatting rules. Neither establishes who wrote a message.

## Anonymous pairs

For two batches of four lists, keep only mutual, unique nearest neighbours
that repeat after reshuffling both batches. Leave ties and unstable choices
ungrouped. Crossing two topics, languages, channel formats and copy conditions
gave 16 settings with four possible pairs each.

| Comparison | First pass | Stable same rule | Stable wrong rule | Left unpaired |
| --- | ---: | ---: | ---: | ---: |
| Profile after exclusions | 32 | 32 | 0 | 32 |
| Shared wording after exclusions | 20 | 0 | 0 | 64 |
| Shared wording including copies | 40 | 0 | 22 | 42 |

Sum absolute differences in uppercase letter percentage and punctuation per
100 words from `style_profile` and `style_changes` v3. Compare against Jaccard
similarity of sets of adjacent case-folded word pairs without crossing gaps.
[Repeated wording](analysis-communications.md#supported-text-operations) v2
found all 64 insertions across both shuffles. Exclude only the inserted spans
in the first two rows. All 22 stable wording errors involved copies.

All 32 profile matches kept the original format. Lowercasing tied alternatives
in the other 32. Keeping only rules 0 and 2 on the left and lowercased 1 and 3
on the right, with no other changes, yielded **2/2 false pairs**. The profile
floor passed at 30 words with 12 distinct and failed at 29/12 and 30/11.
Combining 18 words each from rules 0 and 1 also passed. Leave unresolved
mixtures out. No reliable minimum for grouping follows from these lists.

## Comparisons with references

Each row tests four questions. Triples count **correct / wrong / withheld**
for supported [sequences](analysis-communications.md#compare-two-writers),
supported [quick comparisons](analysis-communications.md#compare-a-pasted-writing-sample)
and unanimous [case search](analysis-communications.md#find-similar-writers)
leads. Absent columns count false leads after removing the generating rule's
whole history. All other absent trials withheld a lead.

| Question | Sequence v1 | Quick | Search v4 | Quick absent | Search absent | Pair wins |
| --- | --- | --- | --- | ---: | ---: | --- |
| Same settings, 36 words | 4/0/0 | 4/0/0 | 4/0/0 | 0 | 0 | 4, 4, 4 |
| Change topic, 36 | 4/0/0 | 4/0/0 | 0/0/4 | 0 | 0 | 1, 0, 4 |
| Spanish list, 36 | 0/0/4 | 0/0/4 | 2/0/2 | 0 | 0 | 0, 4, 4 |
| Lowercase channel, 36 | 2/2/0 | 2/2/0 | 2/0/2 | 2 | 0 | 4, 4, 2 |
| Insert copy, 44 | 4/0/0 | 0/0/4 | 4/0/0 | 0 | 0 | 4, 4, 4 |
| First message, 18 | 0/0/4 | 0/0/4 | 0/0/4 | 0 | 0 | Insufficient |

**Pair wins** count how often the generating rule beat the rival separately
on character cosine, mean PPM cross-entropy and style distance (four trials
each). All four Spanish cosines tied. On topic changes compression always
preferred the same-topic rival. [Pair comparison](pair-authorship.md) v2
with the built-in English vocabulary made no identity decisions on 48 pairs.
Eight had a short side and four shared copied passages.

Only 20/24 case searches per condition were rankable. Spanish sequences gave
two descriptive leads and two poor fits. Removing same-conversation tests
left all four unchanged sequences descriptive only. Quick comparison showed
a nearest style on all four absent copy trials. Sequence, quick and search
kept the insertion but dropped its 18-word source from the rival's profile,
leaving 126 words.

Lowercasing rule 1 reduced capital initials from 12/36 to 0/36. Rules 0 and
1 both had 9/36 short words and no commas. Sequence distance was zero to
rule 0 and 5.56 points to rule 1. Unmasked character patterns still ranked
rule 1 first, so case search withheld the lead.

## Reproduce the controls

Use Python 3.14, revision `a7826850`, test settings and air-gap mode. Rules
`g=0…3` use trees if even and water if odd. Switch topic by swapping lists
or language by using the corresponding Spanish row. Repeat the row three
times, then apply `random.Random(10*k + g).shuffle(words)`. For odd rules
capitalize the first word of each triple unless lowercasing. For rules 2
and 3 append a comma to every third word. Join with single spaces.

```text
oak elm ash pine maple cedar birch spruce willow poplar alder holly
lake bay sea dam marsh creek river brook falls basin coast shore
roble olmo fresno pino arce cedro abedul abeto sauce álamo aliso acebo
lago bahía mar estanque pantano arroyo río riachuelo cascada cuenca costa orilla
```

- Pair left `k=0,1` with right `k=7,8` respectively. Vary only the right.
  Insert copies after word 18 from the rival's first eight words on the
  left (`g XOR 1`). For rule 0 with copying alone, left rule 1 at `k=0`
  supplied characters `[0,43)` for `[102,145)` at `k=7`.
- For references split each list after word 18, keeping any insertion in
  message one. Test `k=7` one change at a time against four conversations
  per rule (`k=0…3`). Use all four rules then three for quick and search.
  Follow the [benchmark scorer](../scripts/evaluate_conversation_writer_ranking.py)
  with generated source lookup only. Sequence uses the generator and rival,
  adding `k=4…6` as daily tests in the question's conversation. Compare each
  joined question separately with those two joined `k=0` lists for pairs.

## Conditions for further work

These lists reuse four rules in one artificial genre. The default topic
also predicts capitalization. Under [#61](https://github.com/aaronspindler/pandect/issues/61),
require a case need and authorized writing with independently confirmed
authorship. Hold out writers, conversations and copy groups together. Set
error limits before testing. Require less review than shared wording at
comparable coverage without more false links. Measure false leads, misses
and abstentions per method, channel, genre and usable length, including
absent writers. Retain the [pairwise gates](pair-authorship.md#training-and-probability).

Keep quick and sequence pastes temporary. Disclose retained search pastes.
Preserve exact versions, offsets, exclusions, settings, contrary examples
and earlier reviews under [case and source checks](analysis.md#retained-processing).
Leave identity and person links untouched.
