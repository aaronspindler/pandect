# Conversation writer ranking benchmark

Find similar writers can abstain and still show the candidate table. Version 3
highlighted a unique average-rank winner that survived changes in method
weights. Version 4 additionally requires the same candidate to rank uniquely
first in each of the three methods. A highlighted candidate is a descriptive
lead. The case probability remains null.

## Trial design

One trial is a complete case search. The evaluator uses the production worker
and replaces only its source-text lookup with the local corpus manifest.
Each questioned writer supplies one preselected conversation per sample size.
The conversation with the most available messages wins, with a conversation-ID
tie break. The evaluator selects one, two, four or eight evenly spread messages
in source-ID order. A writer who lacks the requested number remains in the
attempted count. All retained messages in the disputed dyad and linked
conversation or copy groups are excluded from the references for every writer.

The primary roster contains all other final-partition writers and, in the
present condition, the questioned writer. The paired absent search removes
that writer's entire reference history and recomputes the ranking. Additional
four- and eight-person rosters keep their sizes fixed by replacing the true
writer with a different writer. The distractors are selected by a seeded hash
of writer identities before scoring. Eligible reference data and the number
of rankable candidates may differ between conditions.

The split uses seed 1729 and assigns connected author, conversation and copy
groups to training, development and final partitions before making search
rosters. NUS SMS has 34/12/12 writers in these partitions, with 399 final
messages from 188 conversations. PhotoBook has 36/12/12, with 288 final turns
from 36 games. The unanimity rule was proposed after inspecting NUS results.
The PhotoBook cohort and protocol were frozen before its lead outcomes were
examined. Each source establishes an attributed account or participant.
Independent confirmation of who composed an individual message is unavailable.
[NUS SMS preparation and provenance](pair-authorship-benchmark.md)
and [PhotoBook preparation and provenance](photobook-writer-search.md).

## Held-out results

### All available candidate writers

Each corpus has 12 attempted present and 12 attempted absent searches **at
each message size**. Rankable counts happened to be equal for the two rosters.
“Retained” counts the same previously correct lead on the same search. The
production rule added zero new correct leads. Each pair below gives v3 → v4.

| Corpus | Messages | Rankable in each roster | Correct when present | Correct retained / previously correct | Wrong when present | False leads when absent |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| NUS SMS | 1 | 1 | 0 → 0 | 0/0 | 0 → 0 | 0 → 0 |
| NUS SMS | 2 | 3 | 2 → 1 | 1/2 | 0 → 0 | 1 → 0 |
| NUS SMS | 4 | 7 | 4 → 2 | 2/4 | 0 → 0 | 2 → 0 |
| NUS SMS | 8 | 5 | 2 → 2 | 2/2 | 1 → 0 | 3 → 0 |
| PhotoBook | 1 | 0 | 0 → 0 | 0/0 | 0 → 0 | 0 → 0 |
| PhotoBook | 2 | 0 | 0 → 0 | 0/0 | 0 → 0 | 0 → 0 |
| PhotoBook | 4 | 6 | 0 → 0 | 0/0 | 0 → 0 | 1 → 0 |
| PhotoBook | 8 | 12 | 0 → 0 | 0/0 | 1 → 0 | 3 → 2 |

Across the four sizes NUS retained 5 of 8 correct leads (62.5%) and lost
three. The 6 prior absent-writer false leads dropped to zero. Counting each
query writer once, four NUS accounts had previously produced a correct lead
at some size and three still did. Four accounts produced an absent-writer
false lead under v3 and zero under v4.

PhotoBook had zero previously correct full-roster leads, so its retention
rate is undefined. Its 4 prior absent-writer false leads fell to 2. Three
distinct participants produced at least one such lead under v3 and two under
v4. Across all 48 attempts in each condition, v4 abstained on 43 present and
48 absent NUS searches, and on 48 present and 46 absent PhotoBook searches.

The query writers and enrollment histories recur across sizes. A single
message size supplies only 12 query accounts per corpus. For eight-message
absent trials the v4 rate per **attempted** search was 0/12 on NUS and 2/12 on
PhotoBook. Conditional on this roster design and independent query writers,
two-sided exact 95% binomial intervals are 0–26.5% and 2.1–48.4%. The shared
reference pool and selected participants limit generalization. Pooling all
48 attempts as independent observations would overstate precision.

### Holding roster size fixed

Each row sums four sizes, 48 attempted searches in each condition. The number
in parentheses is the rankable count per condition.

| Corpus | Fixed roster | Correct leads retained / previously correct | Wrong when present, v3 → v4 | False leads when absent, v3 → v4 |
| --- | ---: | ---: | ---: | ---: |
| NUS SMS | 4 (16) | 7/8 | 1 → 1 | 1 → 1 |
| NUS SMS | 8 (16) | 7/9 | 0 → 0 | 4 → 0 |
| PhotoBook | 4 (18) | 3/3 | 4 → 3 | 11 → 8 |
| PhotoBook | 8 (18) | 2/2 | 3 → 1 | 5 → 3 |

The full-roster NUS absent searches had a rankable different writer with a
contributing reference on a query topic in 16/16 rankable trials. In PhotoBook
this occurred in 4/18. The true writer had at least one contributing reference
outside the query topics in 12/16 rankable NUS present trials and 18/18
PhotoBook trials. NUS topics are keyword proxies and PhotoBook topics are image
domains. Neither cohort supplied independently documented shared events. The
output tracks these conditions separately using contributing source IDs.

The [PhotoBook follow-up](photobook-writer-search.md#why-the-full-roster-missed)
traces each lost lead and tests two ways to recover leads on five new full
rosters. Its paired searches track newly introduced absent-writer errors as
well as errors avoided.

### Experimental scoring rules

For every rankable candidate, compare the raw method scores and margins to
the strongest rival against known different-writer scores from the training
partition. Match query/reference genres and word lengths (within a factor
of two). Use one observation per training writer dyad and require at least five
matching dyads. Training uses one present roster of at most eight enrolled
writers per search. Successive variants add the existing symmetric PPM
features, interpretable style distance, then require that the production
leader survive each tested reference-context omission with complete coverage.
An unavailable measurement can result in abstention.

For each variant and roster, freeze the threshold that maximizes correct
development leads under a 5% empirical ceiling on false leads per **rankable
absent development search**, pooling the four message sizes. If no supported
threshold retains a correct lead the variant abstains. Apply the frozen rule
to complete final rosters; test false-lead rates can exceed the development
ceiling. The case product uses v4's descriptive decision.

The following totals cover primary-roster searches across the four sizes.
“Retained” counts previously correct v3 leads. A new correct lead can increase
the total even when fewer previous leads survive.

| Corpus | Experimental signals | Correct (retained / new) | Wrong when present | False leads when absent |
| --- | --- | ---: | ---: | ---: |
| NUS SMS | Background and margin | 4 (3 / 1) | 0 | 0 |
| NUS SMS | Add PPM | 1 (1 / 0) | 0 | 0 |
| NUS SMS | Add PPM and style | 1 (1 / 0) | 0 | 0 |
| NUS SMS | Also require context stability | 0 (0 / 0) | 0 | 0 |
| PhotoBook | Background and margin | 0 (0 / 0) | 0 | 1 |
| PhotoBook | Add PPM | 0 (0 / 0) | 3 | 3 |
| PhotoBook | Add PPM and style | 2 (0 / 2) | 7 | 8 |
| PhotoBook | Also require context stability | 0 (0 / 0) | 0 | 0 |

The first three variants named zero wrong leads in 13 rankable absent NUS
development searches and one each in 21 corresponding PhotoBook searches.
The context variant qualified no full-roster threshold in either corpus.
PhotoBook's two new correct leads with PPM and style came alongside eight
absent false leads. The zero correct leads for the context variant show its
coverage cost. These results support keeping these variants experimental.

## Reproduce

Prepare the NUS and PhotoBook manifests using the source guides above. Run
the commands in the configured repository environment. The JSON contains
aggregate counts, coverage, uncertainty, the method version and a manifest
SHA-256. Synthetic manifests exercise coverage and suppress performance
figures. No individual writer IDs, message bodies or predictions are exported.

```sh
out=data/conversation-writer-ranking
mkdir -p "$out"
uv run --locked --env-file .env python -m scripts.evaluate_conversation_writer_ranking \
  data/pair-authorship-benchmark/nus-sms.json --challengers --roster-sizes 4 8 > "$out/nus-leads.json"
uv run --locked --env-file .env python -m scripts.evaluate_conversation_writer_ranking \
  "$out/photobook.json" --challengers --roster-sizes 4 8 > "$out/photobook-leads.json"
jq -c '.trials[] | select(.requested_roster == "all" and .messages_per_sample == 4 and .donor_in_roster) | {attempted, rankable, stable_correct, correct_retained, correct_lost, correct_new, new_abstained}' "$out/nus-leads.json"
```

The four-message, true-account-present NUS command printed the following.

```json
{"attempted":12,"rankable":7,"stable_correct":4,"correct_retained":2,"correct_lost":2,"correct_new":0,"new_abstained":10}
```

## Earlier NUS ranking comparison

Each size has 12 attempted queries per roster. The table compares version 2
at commit `aa56ea0` with version 3 at commit `3f7dcc93`, using the same manifest, trial builder
and labels. The coverage counts and the number of unique correct first ranks
were identical in both versions. Each pair of counts under “stable” lists
version 2 first and version 3 second.

| Messages | Too few originals | Insufficient to rank | Ranked | Donor uniquely first when present | Stable correct when present, v2 / v3 | Stable wrong when present, v2 / v3 | Stable wrong when absent, v2 / v3 |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 0 | 11 | 1 | 1 | 0 / 0 | 0 / 0 | 0 / 0 |
| 2 | 2 | 7 | 3 | 3 | 2 / 2 | 0 / 0 | 0 / 1 |
| 4 | 4 | 1 | 7 | 5 | 4 / 4 | 1 / 0 | 2 / 2 |
| 8 | 7 | 0 | 5 | 4 | 3 / 2 | 1 / 1 | 2 / 3 |
