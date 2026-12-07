# Single-topic study chat benchmark

Wang and colleagues collected Persuasion for Good by pairing two Mechanical
Turk participants for a chat about donating to one charity. The study recorded
the speaker, recipient, conversation and assigned roles. This benchmark uses
only turns from the participant receiving the request. It measures comparisons
between writers performing the same task and between the same writer responding
to different partners. The dataset is available under Apache 2.0.
[Study paper](https://aclanthology.org/P19-1566/) ·
[ConvoKit field definitions](https://convokit.cornell.edu/documentation/persuasionforgood.html) ·
[Original license](https://gitlab.com/ucdavisnlp/persuasionforgood/-/blob/master/LICENSE)

The preparation script takes one intact turn per conversation, the longest
nonempty persuadee turn within the 6,000-character cap, with source ID breaking
ties. It checks each turn's speaker against the conversation's recorded
persuadee and keeps speakers with at least two retained conversations. This
favors participants who returned to the study and longer answers. Role and
topic are fixed. Survey data and the partner's writing are excluded.

The resulting 374 turns came from 118 participant accounts and 278 recipients.
The split kept 70 writers and 221 turns for training, 24 writers and 70 turns
for calibration, and 24 writers and 83 turns for final evaluation.

| Turns per side | Scored / sampled test pairs | Same / different writer | Same writer with different recipients | ROC-AUC | Brier | False matches | True matches |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 15 / 200 | 9 / 6 | 9 | .796 | .223 | 0 / 6 | 4 / 9 |
| 2 | 47 / 64 | 26 / 21 | 26 | .740 | .349 | 1 / 21 | 10 / 26 |
| 4 | 10 / 10 | 5 / 5 | 4 | .600 | .236 | 3 / 5 | 3 / 5 |
| 8 | 0 / 0 | 0 / 0 | 0 | — | — | — | — |

The character baseline supplied these descriptive results because training folds
lacked cross-topic positives. Every different-writer trial covered the same
topic. Calibration targeted a 5% false-match ceiling before the final test.
Among single-turn pairs, three writer-disjoint negative trials yielded zero
false matches and a one-sided 95% upper limit of 63.2%. With two turns, the
corresponding limit was 31.2% (0/8), and with four turns it was 100% (2/2).
Writers recur among the remaining pairs. One of the five contributing positive
writers supplied 15 of the 26 two-turn positives.

These labels identify recorded study accounts. Each dialogue concerns a separate
donation decision. The number of different-writer pairs tied to the same
documented event was zero in every partition. Message validation requires both
those pairs and same-writer pairs addressed to different recipients, with at
least one of each in training and five of each in calibration and final testing.
This study also lacks independently verified identities and cross-topic trials.
The one-, two- and four-turn artifacts serve descriptive evaluation only.
They return a null case probability. The eight-turn run produced no artifact.
The JSON outputs include the character, PPM and style ablations, calibration
bins and length breakdowns. Embeddings were omitted from this study run.

Run from a configured checkout with a new artifact destination for each model.

```sh
study=data/pair-authorship-benchmark
mkdir -p "$study"
curl -fLsS https://zissou.infosci.cornell.edu/convokit/datasets/persuasionforgood-corpus/persuasionforgood.zip -o "$study/persuasionforgood.zip"
uv run --locked python scripts/prepare-study-authorship.py "$study/persuasionforgood.zip" > "$study/study.json"
for size in 1 2 4 8; do
  uv run --locked --env-file .env python manage.py train_pair_authorship \
    "$study/study.json" "$study/study-model-$size.json" --bundle-size "$size" \
    --seed 1729 --max-pairs 200 --max-false-match-rate 0.05 > "$study/study-run-$size.json"
done
```

The script verifies the archive SHA-256. The generated manifest for this run
has SHA-256 `367f694f370300149af6f4bd012bbb33af58f8abb2f983b13fd4c94ad711a293`.
