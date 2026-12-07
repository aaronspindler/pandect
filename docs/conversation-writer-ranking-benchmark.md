# Conversation writer ranking benchmark

The benchmark asks where a sending account ranks among candidate accounts when
its writing from one conversation is held out. A second run removes the
sending account from the candidate list. A stable leader in that run is a
false lead. The sender labels come from the NUS SMS release. Independent
confirmation of the human writer is unavailable. [SMS corpus preparation and
label provenance](pair-authorship-benchmark.md)

## Trial design

The fixed seed of 1729 reserves the same 12 accounts and 399 messages used for
the final SMS partition in the pairwise benchmark. They span 188 direct
conversations. No regression, threshold or model was fitted for the search
experiment. Each trial uses the ordinary local search scorer with a frozen
inventory. A read-only adapter supplies the exact source text from the local
manifest. The search's original exclusion, measurement and ranking code runs
for every trial.

Each account contributes one questioned conversation per size. The evaluator
selects the conversation containing the most of that donor's messages before
scoring. It breaks count ties by conversation ID, then selects one, two, four
or eight evenly spaced messages in source-ID order. The largest-conversation
choice favors active conversations. A donor with too few originals for a size
stays in the attempted denominator.

The scorer receives a separate questioned-contact label. Its potential
references come from the other conversations of all twelve donors, including
the questioned donor when present. Both sides of the disputed dyad and any
connected copy or conversation group are withheld. The absent run drops all
reference writing of the questioned donor before the worker builds profiles
and recomputes ranks. The corpus's topic keywords and anonymization tokens
remain in the input, as they would on a conversation original. The normal
quote and masking rules apply with an empty case-specific name list.

Counts distinguish a unique first rank from a stable lead. A first rank can
change with the method weights. Where multiple candidates tie first, the
benchmark records a tie. Median donor rank includes only queries where the
donor obtained a combined rank. Estimates from different sizes reuse the
same writers and references. The small, selected sample limits how far
these observations generalize.

## Held-out results

Each size has 12 attempted queries per roster. The table compares version 2
at commit `aa56ea0` with version 3, using the same manifest, trial builder
and labels. The coverage counts and the number of unique correct first ranks
were identical in both versions. Each pair of counts under “stable” lists
version 2 first and version 3 second.

| Messages | Too few originals | Insufficient to rank | Ranked | Donor uniquely first when present | Stable correct when present, v2 / v3 | Stable wrong when present, v2 / v3 | Stable wrong when absent, v2 / v3 |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 0 | 11 | 1 | 1 | 0 / 0 | 0 / 0 | 0 / 0 |
| 2 | 2 | 7 | 3 | 3 | 2 / 2 | 0 / 0 | 0 / 1 |
| 4 | 4 | 1 | 7 | 5 | 4 / 4 | 1 / 0 | 2 / 2 |
| 8 | 7 | 0 | 5 | 4 | 3 / 2 | 1 / 1 | 2 / 3 |

Version 3 produced one tied first rank in each four-message roster and none
at the other sizes. Version 2 had no ties. In each version, every rankable
donor-present trial included a rank for the donor. Its median was first at
each size. Across both rosters, all 70 version 3 searches that had enough
originals to run returned `probability: null`. The 26 other attempted trials
had too few original messages for the requested size.

These results show no consistent accuracy gain. In particular, three of the
five rankable eight-message queries still produced a stable leader after the
donor was removed. The evaluation measures the account ranking only. It
supplies neither a deployment base rate nor a calibration for a selected
candidate. The source pool contains one SMS genre, and topics and wording
shared by participants can influence the ranks.

## Reproduce

Prepare the local manifest following the NUS corpus preparation instructions,
then run from the configured repository root. The evaluator reads the manifest
and emits aggregate JSON. It omits donor identifiers, original wording and
per-conversation predictions. Synthetic manifests exercise availability and
suppress performance counts. [Prepare the NUS manifest](pair-authorship-benchmark.md#reproduction)

```sh
out=data/conversation-writer-ranking
mkdir -p "$out"
uv run --locked --env-file .env python -m scripts.evaluate_conversation_writer_ranking \
  data/pair-authorship-benchmark/nus-sms.json --seed 1729 > "$out/evaluation.json"
jq -c '.trials[] | select(.messages_per_sample == 4 and .donor_in_roster) | {attempted,rankable,first_correct,first_tied,stable_correct,stable_wrong,probability_null}' "$out/evaluation.json"
```

The four-message, donor-present result from version 3 printed the following.

```json
{"attempted":12,"rankable":7,"first_correct":5,"first_tied":1,"stable_correct":4,"stable_wrong":0,"probability_null":8}
```

The JSON includes the method version and SHA-256 of the sorted-key JSON
serialization of the corpus. To repeat the version 2 comparison, run the same
script and input manifest in a checkout of `aa56ea0`.
