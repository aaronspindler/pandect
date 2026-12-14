# Leave-one-dataset-out writer searches

This experiment tests a filter and a new ranking against the
[version 4 rule used in the case workspace](analysis-communications.md#reading-the-result).
The experimental results below do not change how Pandect chooses a lead.

## Results across four datasets

Filtering the current rule's lead retained **12 of 14 correct leads** and
removed **12 of 31 absent-writer false leads**. The filter introduced zero
new leads. Across 672 held-out searches per condition, the absent-writer
naming rate fell from 4.61% to 2.83%, a 38.7% relative reduction. Among the
279 rankable searches per condition, the rate fell from 11.11% to 6.81%.
Wrong leads when the writer was present fell from 20 to 13.

| Held-out dataset | Attempted per condition | Rankable per condition | Correct retained / previously correct | Correct lost | Absent false leads, v4 → filter |
| --- | ---: | ---: | ---: | ---: | ---: |
| PhotoBook | 288 | 127 | 3/3 | 0 | 21 → 15 |
| Wikipedia talk replies | 240 | 90 | 0/2 | 2 | 7 → 1 |
| Persuasion for Good | 96 | 46 | 4/4 | 0 | 3 → 3 |
| NUS SMS | 48 | 16 | 5/5 | 0 | 0 → 0 |
| **Total** | **672** | **279** | **12/14** | **2** | **31 → 19** |

The 12 retained searches represented 10 of the 11 distinct accounts for which
v4 generated a correct lead. Both lost leads involved the same Wikipedia
editor at different sample sizes. The filter preserved all seven correct
eight-message leads and removed four of 15 absent-writer errors at that size.
Wikipedia supplied no rankable eight-message searches. The sample sizes
overlap for each writer, and writers in a roster share rival references.
The pooled figures count searches and give more weight to larger datasets.

### Comparison on the three earlier external datasets

These are the same 384 attempts per condition in the published
[frozen-model transfer test](frozen-writer-transfer.md). Of those attempts,
152 per condition were rankable.

| Decision rule | Correct retained | Gained | Lost | Absent false leads |
| --- | ---: | ---: | ---: | ---: |
| Current rule | 11 | 0 | 0 | 10 |
| Frozen PhotoBook model and original cutoff | 1 | 0 | 10 | 1 |
| Filter with PhotoBook weights and source-selected cutoff | 7 | 0 | 4 | 3 |
| Filter with multi-dataset weights and source-selected cutoff | 9 | 0 | 2 | 4 |

Holding the filter and cutoff-selection procedure fixed isolates the training
comparison. Pooling training data preserved two additional correct SMS leads
and allowed one additional absent-writer error in Wikipedia. The larger
difference from the earlier frozen model also reflects changing how the model
uses the current rule and how the cutoff is selected.

### Replacing the current nominee

The secondary reranker named 11 correct leads across all four folds. It
retained one previous correct lead, gained ten and lost thirteen. It removed
29 previous absent-writer errors and introduced 15 on other searches,
bringing the total from 31 to 17. Its 11 correct calls cover eight
distinct writers. Filtering performed better for the specific aim of
preserving existing correct leads.

## Protocol

Each fold withholds one complete conversation dataset. The other three
provide training and development data. Each search compares the same questioned
writing against the current v4 rule and the two experimental rules. The test
rosters, exclusions and 1-, 2-, 4- and 8-message questions are the ones used
in the [PhotoBook study](photobook-writer-search.md) and the
[external transfer study](frozen-writer-transfer.md).

The primary experiment tests a **filter on current leads**. A regularized
logistic model scores the candidate v4 would name and every other candidate
with complete features. For the v4 candidate, the filter adds the candidate's
model score and its signed margin over the highest-scoring rival. It can
retain that candidate or abstain. The secondary experiment tests **reranking**
with the same fitted model. It proposes its own unique first choice, adding
that candidate's score and its gap over second place. A tie produces no
proposal. Missing required features leave the search undecided.

The model uses three raw style scores (writing habits, character four-grams
and topic-masked four-grams) and five style distribution comparisons
(initial case, terminal punctuation, punctuation use, function words and
word lengths). Scaling and regularized logistic regression use only the
training portions of the three source datasets. Each dataset has equal
total weight, split equally among contributing query writers and equally
between same-writer and different-writer examples within each writer.

Each rule receives the least restrictive cutoff that meets both constraints
on the pooled source development searches. Absent-writer errors may be
at most half the v4 count, rounded down, and wrong leads with the writer
present may be at most the v4 count. Tied scores enter or leave together.
One cutoff per rule applies across all message sizes and rosters in that
fold. The error budget is a development target. The held-out outcomes
determine whether it transfers.

On the three targets outside PhotoBook, a control holds the filter and
development searches fixed and uses the original PhotoBook model weights.
This separates the effect of pooling training data from the effect of
filtering the current rule and choosing a new cutoff. The earlier fully
frozen PhotoBook reranker supplies the comparison with the previous study.

These four datasets have been examined in previous experiments. Withholding
an archive from fitting and calibration tests transfer across datasets.
Prior knowledge of the domains informed this protocol.

### Corpus roles and leakage checks

| Dataset | Training writers when a source | Development writers when a source | Test writers when held out |
| --- | ---: | ---: | ---: |
| PhotoBook | 36 | 12 | 72 |
| Wikipedia talk replies | 36 | 24 | 60 |
| Persuasion for Good | 12 | 12 | 24 |
| NUS SMS | 34 | 12 | 12 |

PhotoBook and SMS use their previously established training and development
partitions. The PhotoBook test includes the original test roster plus five
independent confirmation rosters. For Wikipedia and Persuasion for Good,
odd-numbered rosters serve as training data and even-numbered rosters as
development data in the other datasets' folds. All their rosters serve as
test data when that dataset is held out. The 14 held-out rosters have 12
enrolled accounts when the writer is present and 11 when absent. The training
searches use the available source roster, including all 36 PhotoBook or
34 SMS training writers. Candidate profiles always stay within their own
dataset and roster.

The input audit covers 5,340 documents. It checks pinned manifest identities,
authors, conversations, source IDs and copy groups, both on raw scoring
text and with recorded exclusions. Some unscored dialogue partners appear
in more than one original PhotoBook partition. Only the recorded author's
side supplies writing. On separate platforms the labels identify accounts
and do not independently establish human authorship.

## Reproduce

Prepare the manifests with the [external transfer commands](frozen-writer-transfer.md#reproduce)
and the [PhotoBook confirmation commands](photobook-writer-search.md#reproduce).
The report includes all four models, their cutoffs and development outcomes,
paired test outcomes by message count, and filter outcomes by roster.
It contains aggregate measurements and no writer identifiers or message text.

```sh
out=data/conversation-writer-ranking
uv run --locked --env-file .env python -m scripts.evaluate_multicorpus_writer_search \
  "$out" data/pair-authorship-benchmark/nus-sms.json > "$out/multicorpus-search.json"
jq -c '.all_datasets.gate | {correct_leads, absent_false_v4_selected}' "$out/multicorpus-search.json"
```

The final command produced the following.

```json
{"correct_leads":{"retained":12,"gained":0,"lost":2},"absent_false_v4_selected":[31,19]}
```
