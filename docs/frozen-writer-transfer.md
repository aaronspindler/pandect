# Cross-dataset test of Find similar writers

This experiment applies the eight-feature model from the [PhotoBook recovery
study](photobook-writer-search.md#frozen-style-scores) to conversations from
other sources. The coefficients include the original feature scaling.
The score of the first candidate plus its gap over the runner-up must reach
**3.1452554792101637** to name a writer. A tie gives no lead. The same frozen
parameters, feature order, eligibility checks and cutoff apply to each target.
The output includes a SHA-256 digest of the model and of each corpus manifest.
The model produces a decision score and supplies no authorship probability.

**Across the three external datasets, the frozen model retained one of 11
correct leads, gained none, and lost ten.** It named someone on one of 384
absent-writer attempts, compared with ten under the current rule. The single
false lead came on a search where the current rule abstained. These counts
are descriptive totals across different populations.

| Dataset | Attempts per condition | Rankable per condition | Correct, current → frozen | Retained | Gained | Lost | False leads when absent, current → frozen |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Wikipedia replies | 240 | 90 | 2 → 0 | 0 | 0 | 2 | 7 → 0 |
| Persuasion for Good | 96 | 46 | 4 → 1 | 1 | 0 | 3 | 3 → 1 |
| NUS SMS | 48 | 16 | 5 → 0 | 0 | 0 | 5 | 0 → 0 |
| **Total** | **384** | **152** | **11 → 1** | **1** | **0** | **10** | **10 → 1** |

The absent-writer naming rate fell from 2.60% (10/384) to 0.26% (1/384) per
attempt, or from 6.58% (10/152) to 0.66% (1/152) among rankable searches.
Every rankable search in these runs had the inputs required by the frozen
model. With the writer present, the current rule named a wrong account on
eight searches and the frozen rule on zero. All ten lost correct leads
became abstentions. The current rule's 11 correct searches represented
eight distinct accounts. The frozen model correctly named one.

The [multi-dataset follow-up](multicorpus-writer-search.md) fits on three
datasets at a time and tests whether filtering existing leads can preserve
more correct leads on the fourth.

## Comparison

The v4 comparison uses all eligible reference writing and requires the same
unique, weight-stable leader across its three methods. Each paired trial
runs both rules on the same evidence. The writer-present roster contains
12 accounts. The corresponding absent trial removes that writer's full
history and recomputes the search over the other 11. The questioned
conversation, exchanges with that recipient, and linked passages are held
out of the reference histories. No writer labels from the target enter model
fitting, threshold selection, or feature scaling.

Each roster contributes one question per account at each of 1, 2, 4 and 8
messages. Attempts with insufficient writing remain in the totals. A correct
lead is retained when both rules name the recorded writer on the same query.
A gain includes a previously abstained or wrongly named query that becomes
correct. A loss is a previously correct query that becomes wrong or
abstains. An absent-writer error counts any named writer. The machine-readable
results also distinguish prior errors removed, newly introduced errors,
and cases where both rules named someone.

## Corpora

- **Wikipedia talk-page replies.** Conversations Gone Awry records the editor,
  thread, and parent comment. Its conversations were collected for a study
  of derailment and include paired discussions. Five disjoint rosters contain
  313 intact replies from 60 editors across 180 threads. Each editor supplied
  replies to three different people on three separate pages. Source headers,
  self-replies, IP and apparent bot accounts, and comments bearing detectable
  signatures, account mentions or markup were excluded. The rules favor
  repeat editors and longer eligible exchanges. [ConvoKit corpus description](https://convokit.cornell.edu/documentation/awry.html)
- **Persuasion for Good.** Pairs of study participants discussed a charitable
  donation. Comparing only writers receiving the request holds role and topic
  constant. This archive also supplied an earlier pairwise benchmark. The
  transfer test includes 24 repeat participants in two rosters, 72 dialogues,
  and 576 intact turns. Each writer supplied eight evenly spaced eligible
  turns from each of three partners. The selection excluded repeated normalized
  utterances and dialogues with cross-dialogue copy links. [Study and source fields](https://convokit.cornell.edu/documentation/persuasionforgood.html)
- **NUS SMS.** The established final partition contains 12 previously examined
  donor accounts, 399 direct messages, and 188 recipient conversations.
  Their prior use makes this a transfer check on familiar data. Earlier SMS
  results used models fitted on other SMS authors. [Preparation and corpus provenance](pair-authorship-benchmark.md)

Roster construction used source labels, lengths, seeded ordering and copy
checks before prediction. The evaluator audited each target against the
original PhotoBook corpus for shared account labels, conversation and source
IDs, and detectable copied passages. The attribution labels refer to editor,
study or sending accounts. Separate platforms do not provide a shared
registry of verified human writers.

## Coverage by question length

Each cell gives **rankable searches / attempted searches** in each condition.
The four sample sizes reuse writers and reference rosters.

| Dataset | 1 message | 2 messages | 4 messages | 8 messages |
| --- | ---: | ---: | ---: | ---: |
| Wikipedia replies | 35/60 | 45/60 | 10/60 | 0/60 |
| Persuasion for Good | 2/24 | 1/24 | 19/24 | 24/24 |
| NUS SMS | 1/12 | 3/12 | 7/12 | 5/12 |

On Wikipedia, none of the 60 writers had eight eligible replies to the same
partner in the questioned thread. All 24 donation-chat writers did. At eight
turns there the frozen rule retained one of the current rule's three correct
leads, gained none, and lost two. The current rule named someone on two of
24 absent trials at that length and the frozen rule on zero. The frozen
model's one absent-writer error occurred at four messages.

On NUS SMS the highest decision statistic was 2.984 with the writer present
and 2.924 with the writer absent. The correct sender was the frozen model's
unique top candidate on ten of 16 rankable present searches, but all scores
fell below the PhotoBook cutoff. The experiment preserved that cutoff
throughout. The low false-lead count should be read alongside the loss of
correct leads and the differing message lengths, roles and conversation
topics. These results do not support replacing the current rule.

## Reproduce

Generate the original `photobook.json` using the [PhotoBook preparation
command](photobook-writer-search.md#reproduce). Prepare the existing NUS SMS
manifest using the [short-message benchmark](pair-authorship-benchmark.md).
Use the pinned Persuasion for Good archive from the [study preparation
guide](pair-authorship-study.md). The model parameters are included in
[photobook-writer-style-v1.json](../scripts/photobook-writer-style-v1.json).

Both preparation commands check the archive and PhotoBook manifest before
writing any rosters. Supply regular files directly. File symlinks are rejected.
Relative paths must resolve inside the working directory. Use absolute paths
for study files stored elsewhere. The commands verify both input checksums.

```sh
out=data/conversation-writer-ranking
study=data/pair-authorship-benchmark
mkdir -p "$out"
curl -fLsS https://zissou.infosci.cornell.edu/convokit/datasets/conversations-gone-awry-corpus/conversations-gone-awry-corpus.zip -o "$out/cga-wiki.zip"
uv run --locked --env-file .env python -m scripts.prepare_wiki_writer_transfer \
  "$out/cga-wiki.zip" --source "$out/photobook.json" --output-dir "$out"
uv run --locked --env-file .env python -m scripts.prepare_persuasion_writer_transfer \
  "$study/persuasionforgood.zip" --source "$out/photobook.json" --output-dir "$out"
uv run --locked --env-file .env python -m scripts.evaluate_frozen_writer_transfer \
  --source "$out/photobook.json" "$out"/cga-wiki-[1-5].json > "$out/wiki-frozen-transfer.json"
uv run --locked --env-file .env python -m scripts.evaluate_frozen_writer_transfer \
  --source "$out/photobook.json" "$out"/persuasion-transfer-[1-2].json > "$out/persuasion-frozen-transfer.json"
uv run --locked --env-file .env python -m scripts.evaluate_frozen_writer_transfer \
  --source "$out/photobook.json" --test-split "$study/nus-sms.json" > "$out/nus-frozen-transfer.json"
jq -c '.pooled.all_sizes | {correct_leads, absent_false_v4_selected}' "$out/persuasion-frozen-transfer.json"
```

The final command printed the following.

```json
{"correct_leads":{"retained":1,"gained":0,"lost":3},"absent_false_v4_selected":[3,1]}
```
