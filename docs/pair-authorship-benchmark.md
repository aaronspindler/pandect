# Short-message authorship benchmark

No bundle size qualified for a shared-authorship probability. The NUS English
SMS Corpus provides participant-donated, device-exported messages. It can test
whether writing from one sending account resembles other writing attributed to
that account. Confirming which person composed a particular SMS requires
separate evidence. [NUS release](https://github.com/kite1988/nus-sms-corpus)

## Source and sampling

Tao Chen and Min-Yen Kan asked contributors for personal messages they had
written and sent themselves. The researchers describe their permission to
release a public corpus and the anonymization of phone numbers and message
content. The benchmark uses only English records marked `send` from
`SMS Export` or `SMS Upload`. In all 43,818 such records the contributor
and source-number fields contain the same pseudonym. They provide one account
identifier. The benchmark records the provenance as `attributed`.
[Chen and Kan, *Creating a Live, Public Short Message Service Corpus*](https://arxiv.org/abs/1112.2468)

The preparation script requires the checksum of the March 9, 2015 English XML
ZIP. It keeps the published message text and original record ID. It removes
repeated whole messages after case and whitespace normalization and skips
explicit forwarded prefixes. The four topic proxies are education, meals,
transport and work. Each included SMS matches the published keyword list for
exactly one proxy. The script marks the trigger words and recognized corpus
anonymization tokens as exclusions at their original offsets. Related vocabulary,
personal names, unmarked forwards and shared subject matter can still influence
the scores. These categories describe lexical content. The archive supplies
no verified event IDs or topic annotations.

Selection cycles through topics and recipients with a limit of 60 messages per
donor. A conversation is the entire unordered source/recipient pair across the
release. Pairing keeps conversations and linked copies separate, even across
sides of the same trial. Each bundle draws from distinct source groups within
one donor, genre and proxy topic. The manifest has 1,571 SMS, 58 donor IDs and
639 dyads. Forty-eight donors have multiple recipients in the retained sample.
The median message length is 12 whitespace-delimited tokens before exclusions.
Training, calibration and final testing respectively contain 884,
288 and 399 messages from 34, 12 and 12 disjoint donors.

## Held-out results

The seed was 1729, the maximum was 200 pairs per partition and the calibration
false-match ceiling was 5%. Measurement requires 30 usable words and 12 distinct
words per side. Counts below refer to held-out account-attributed trials.
Positive means same donor. Negative means different donors.

| Messages per side | Scoreable / sampled | Positive / negative | Cross-topic positive / same-topic negative | Different-recipient positives |
| ---: | ---: | ---: | ---: | ---: |
| 1 | 5/200 | 3/2 | 1/0 | 3 |
| 2 | 34/200 | 23/11 | 11/4 | 23 |
| 4 | 138/200 | 85/53 | 46/29 | 85 |
| 8 | 14/14 | 7/7 | 4/4 | 7 |

The table below gives held-out ROC-AUC, Brier score and false matches over
negative trials at the calibration-selected threshold. Each row uses the same
trials across its four columns. One-message training had zero scoreable
negative trials. Eight-message calibration had one positive and one negative.
Its development folds had too few donors and pairs to choose among methods.
The fallback character model returned a constant score with no decision threshold.
The split contains a single genre. For four-message bundles, 136 of 138
scoreable pairs have fewer than 100 words on the shorter side. The other two
pairs are positive, which precludes a longer-length false-match estimate.

| Size | Character | + PPM | + style measurements | + embeddings |
| ---: | --- | --- | --- | --- |
| 1 | unavailable | unavailable | unavailable | unavailable |
| 2 | .905 / .259 / 0 of 11 | .889 / .241 / 0 of 11 | .889 / .239 / 0 of 11 | .921 / .205 / 0 of 11 |
| 4 | .704 / .240 / 3 of 53 | .680 / .246 / 2 of 53 | .672 / .247 / 2 of 53 | .711 / .233 / 3 of 53 |
| 8 | .500 / .250 / unavailable | .429 / .255 / 0 of 7 | .551 / .256 / 0 of 7 | .245 / .273 / 2 of 7 |

Among the three baseline methods, development folds selected character plus PPM
at size two and character alone at size four. When the local embedding snapshot
was available, the folds selected the four-method model at both sizes.
The two- and four-message embedding fits reduced held-out Brier score relative
to the first three methods. The eight-message fit increased it. At four
messages the full model accepted 22/85 positives and 3/53 negatives (5.66%).
Restricting negatives to one trial per donor left three independent dyads and
zero false matches, a one-sided 95% upper bound of 63.2%. Trial reuse and the
small number of independent donors limit precision. Eight-message trials cover
five held-out donors, and only three contribute positive pairs.

For the four-message embedding fit the five calibration bins, from lowest to
highest, had 20, 33, 30, 23 and 32 test pairs. Their mean fitted probabilities
were .146, .271, .497, .718 and .934, with observed same-donor fractions .300,
.545, .667, .652 and .812. The JSON reports include each method's full calibration
curve, lengths, sensitivity, uncertainty and coverage. The scoreable calibration
fraction of same-donor pairs was 3/8 for size two, 42/84 for size four and 1/2
for size eight. These are experimental sampling proportions. No operational
base rate or shared-authorship probability follows from them.

The split, sampling rules and topic proxies were fixed before scoring. During
implementation, the team inspected preliminary results and subsequently added
minimum support requirements for choosing a method in development folds.
The final protocol was rerun on the same held-out donors. Treat the numbers as
exploratory held-out measurements. Independent confirmation requires fresh
participants and independently established authorship.

### Frozen vocabulary comparison

The bundled vocabulary has 733 character four-grams from 12 illustrative
training documents. An alternative vocabulary fitted once on 884 training SMS
had 19,239. On the 399 final-test documents, in-vocabulary coverage rose from
5,609/25,167 four-gram occurrences (22.29%) to 20,103/25,167 (79.88%). The
number of documents yielding a vector rose from 361 to 393. Raw cosine ROC-AUC
on common scoreable trials changed from .833 to 1.000 for single messages,
.826 to .905 for size two, .606 to .704 for size four and .408 to .306 for size
eight. The single-message result covers five pairs. This experiment does not
establish a probability or a general advantage on other populations.

## Reproduction

From a configured checkout, run the following commands with a new local output
directory. Files include the research corpus and model parameters. Keep them
under ignored `data/` or outside Git. The preparation script has no network
access. The ZIP SHA-256 is
`bf73d77fce35c703dab21826cd2c1698205358c2c25b2d43da1f08671b825bdc`.

```sh
out=data/pair-authorship-benchmark
mkdir -p "$out"
curl -fLsS https://raw.githubusercontent.com/kite1988/nus-sms-corpus/master/smsCorpus_en_xml_2015.03.09_all.zip -o "$out/nus.zip"
uv run --locked python scripts/prepare-nus-authorship.py "$out/nus.zip" > "$out/nus-sms.json"
for n in 1 2 4 8; do
  uv run --locked --env-file .env python manage.py train_pair_authorship \
    "$out/nus-sms.json" "$out/model-$n.json" --bundle-size "$n" \
    --seed 1729 --max-pairs 200 --max-false-match-rate .05 > "$out/run-$n.json"
done
uv run --locked --env-file .env python manage.py evaluate_authorship_vocabulary \
  "$out/nus-sms.json" --seed 1729 --max-pairs 200 > "$out/vocabulary.json"
```

The four-message report yielded this coverage summary.

```console
$ python3 -c 'import json,sys; r=json.load(open(sys.argv[1])); c=r["evaluation"]["coverage"]["test"]; print(json.dumps({k:c[k] for k in ("authors","sampled_pairs","scored_pairs","measurement_abstentions")}))' data/pair-authorship-benchmark/run-4.json
{"authors": 12, "sampled_pairs": 200, "scored_pairs": 138, "measurement_abstentions": 62}
```

To reproduce the embedding column, obtain the snapshot explicitly and run the
same four sizes with the local snapshot options. Inference stays offline.

```sh
revision=d7d0f5ca829316a8f5695e49dfce80b86db5e76c
uv run --locked --with sentence-transformers==6.3.0 hf download AnnaWegmann/Style-Embedding \
  --revision "$revision" --cache-dir "$out/models"
for n in 1 2 4 8; do
  uv run --locked --with sentence-transformers==6.3.0 --env-file .env python manage.py \
    train_pair_authorship "$out/nus-sms.json" "$out/embedding-model-$n.json" \
    --seed 1729 --max-pairs 200 --bundle-size "$n" --max-false-match-rate .05 \
    --embedding-revision "$revision" --embedding-directory \
    "$out/models/models--AnnaWegmann--Style-Embedding/snapshots/$revision" \
    > "$out/embedding-evaluation-$n.json"
done
```

## Blinded intake for independently confirmed authors

For a separate, authorized study, place a source manifest with `version`,
`population`, `language` and `documents` in a private directory. Each document
has an opaque, stable `id`, original `text` and optional `exclusions`. Declare
`provenance: synthetic` on fixtures. Prepare a review worksheet before running
any model or inspecting its scores.

```sh
uv run --locked python scripts/review-pair-corpus.py "$out/sources.json" > "$out/blind.json"
```

Give the worksheet and access to the independent source records to a reviewer.
The worksheet supplies IDs and source hashes. It omits existing author labels,
text and model predictions. The reviewer records their identifier, `confirmed`
or `exclude` for every original, a pseudonymous author and an `author_reference`
locating separate evidence of composition (for instance a witnessed writing
session). A display name, account ID or model score alone cannot confirm that
label. Record the conversation, topic, genre and, when known, recipient.
For discussions of the same specific event, use the same global `event` ID
and a corresponding `event_reference`. Different events can share a topic.
Use separate conversations for same-event controls. Leave event data blank
where corroboration is unavailable.

```sh
uv run --locked python scripts/review-pair-corpus.py "$out/sources.json" \
  --review "$out/blind.json" > "$out/reviewed.json"
```

The assembler checks source digests, completeness, uniqueness and references.
It preserves the originals, review references and excluded document IDs.
The reviewer establishes the facts behind each reference. The trainer checks
whether the resulting corpus supports model selection, calibration and held-out
qualification. This benchmark supplied no independent human labels or verified
same-event comparisons. [Pair authorship guide](pair-authorship.md)

The controlled Persuasion for Good chat study provides a complementary test
of participant-labeled dialogue under a shared prompt.
[Controlled-dialogue benchmark](pair-authorship-study.md)
