# Compare two writing samples

In **Case overview → Analyze evidence → Compare two writing samples**, choose two
nonoverlapping groups of original Text or text messages. Assign every selection
to **First writing sample** or **Second writing sample**. Each side accepts one to eight documents, up to 6,000 Unicode
characters per original. An owner or editor can queue the comparison. Current
case members can reopen the result in Processing, follow the cited examples, and
download the complete JSON. The worker verifies the selected source versions.
Case comparisons run locally with the three baseline methods.

## Reading a result

The reader opens with **Similar usage** and **Different usage** alongside one
another. Each side shows up to three representative passages from distinct source
groups. The highlight opens the exact occurrence in the retained original.
A disclosure groups features when primary citations overlap on either side, while keeping
each feature's count and denominator available. For example, two contractions
in two opportunities in a single message have different evidential value from
the same choice across many independent messages. Each observation gives the
count and denominator, documents containing the feature, estimated number of
distinct source groups, and original examples where available. Open the cited
original to check its context. Range endpoints are zero-based Unicode character
positions, with the end excluded. A cited alternative such as “cannot” can
explain a zero count for “can't”.

Counts include all selected documents. The linguistic comparison gives each
group of potentially dependent documents equal weight. Exact duplicate included
texts count once in that group's rate. An eight-word overlap or identical word
sequence can link documents. Actual independence still depends on conversation,
editing and copying history. The match/difference headings describe the
observations' direction. Sparse observations and high-prevalence forms offer
little basis for identifying a writer. Counts of matching features are never
added up to estimate probability.

**Documents and excluded passages** identifies marked ranges and the retained
sources. The analysis copy keeps original case, line endings, emoji, punctuation
and spelling. The analysis skips quoted reply lines, paired double-quote
candidates, recognized forwarded-message history, email signature delimiters,
and investigator-marked exclusions. Under **Options**, enter exact boilerplate
or copied wording, one phrase per line. A source with more than 200 automatic
quotation candidates can be excluded in full. Authorial scare quotes may be
excluded by the heuristic. Unmarked signatures, paraphrases, templates and
co-authorship can remain. No measured sequence crosses an excluded span.

## Measurements and limits

- **Character 4-gram cosine** uses scikit-learn TF-IDF with vocabulary and IDF
  learned from training documents only. The built-in offline reference is
  versioned synthetic English writing, 12 documents and 733 distinct 4-grams.
  The report shows how many raw 4-gram occurrences in each original have a
  frozen weight. Repeated occurrences count toward both totals. A document with no in-vocabulary 4-grams
  yields a missing cosine.
- **PPM** trains an order-three character predictor on each source and measures
  the other source in bits per Unicode character, with escape probabilities for
  unseen symbols. The two directions, their mean and their absolute difference
  are retained. Lower entropy indicates better prediction.
- **Style distance** averages normalized differences within each observed
  family, then weights the families equally. English function words,
  contractions and spelling alternatives, capital usage, punctuation runs
  and length distributions are inspectable. Word and sentence boundaries
  follow the documented implementation's English-oriented rules.
- **Optional style embeddings** use a locally prepared snapshot. A frozen model
  encodes bounded chunks without discarding document tails. The comparison uses
  character-weighted pooling and cosine. The model was trained for English
  style similarity. [Style-Embedding model card](https://huggingface.co/AnnaWegmann/Style-Embedding)

Each copy-linked group pair gets one vote. Within each group pair the scorer
takes the median across distinct measurable document pairs. It then takes the
median across measurable group pairs. PPM mean and difference derive from the
two summarized directions. Each method has its own coverage. An unavailable
pair stays visible.

Open **Individual document comparisons** to inspect the two originals and their
raw scores. When either side has multiple groups, **Effect of omitting one source
group** shows the range and names the omission that changes each measurement
most. It also names any group whose omission makes a measurement unavailable.
The JSON includes every omission and all member document IDs. This checks
dependence on the selected writing. It does not estimate population uncertainty.

Each side needs 30 usable words, counting the longest document per copy-linked
group, and 12 distinct words to meet the descriptive minimum. Below it, available
measurements remain inspectable.

## Local command and Python API

After [local setup](development.md#first-run), run the synthetic example
from the checkout. The command works independently of the case workflow.

```sh
uv run --locked --env-file .env python manage.py compare_authorship --example
uv run --locked --env-file .env python manage.py compare_authorship --example --format json
```

The first command produced the following report.

```text
Pairwise authorship comparison
A · 1 document, 36 usable words
B · 1 document, 35 usable words
Same-author probability unavailable. No calibrated model was supplied.
Similar usage
  Initial capital (words with case)
  A 4/36 · 1/1 documents · 1/1 source groups with opportunities
    【I】 can't sign the form today. [inspection-note 37–38]
  B 3/35 · 1/1 documents · 1/1 source groups with opportunities
    【I】 cannot release the keys today. [dispatch-note 0–1]
  Overlapping citations (A and B) also illustrate Function word “i”, Words of 1–3 letters, Sentences of 1–6 words.
  Distinctiveness is unknown.
Different usage
  “can't” among “can't” / “cannot” (can't / cannot)
  A 2/2 · 1/1 documents · 1/1 source groups with opportunities
    I 【can't】 sign the form today. [inspection-note 39–44]
  B 0/2 · 0/1 documents · 0/1 source groups with opportunities
    I 【cannot】 release the keys today. [dispatch-note 2–8]
  Distinctiveness is unknown. Sparse observation.
Marked or quoted material was excluded. Unmarked quotations, signatures or templates may remain.
Both sides use “please”. Shared subject matter may contribute to resemblance.
These observations explain the style measurement. Other writers can share them.
Character 4-gram cosine · 0.4904
PPM A predicting B (bits/character) · 3.4164
PPM B predicting A (bits/character) · 3.9338
Mean PPM cross-entropy · 3.6751
Directional PPM difference · 0.5174
Style distance · 0.1762
  A · inspection-note · 93/177 character 4-grams in vocabulary
  B · dispatch-note · 84/193 character 4-grams in vocabulary
Character training corpus · pandect-synthetic-english-v1 (12 documents)
Method version · pair-authorship-2
```

For your own sample, replace `--example` with `--manifest PATH`. Supply a UTF-8
JSON object with `left` and `right` lists. Every document has a distinct string
`id`, exact `text` and optional `exclusions` containing objects with integer
`start`, integer `end` and a `reason`. Retain the manifest with the originals.
The command reads only the supplied inputs. The case workflow binds identifiers
to immutable case records. Keep case material and artifacts private.

```python
from text.analysis.pair_comparison import compare_documents, human_report
from text.analysis.pair_linguistics import prepare_document

result = compare_documents(
    [prepare_document("first-note", first_text)],
    [prepare_document("second-note", second_text)],
)
print(human_report(result))
```

## Training and probability

The baseline has no labeled calibration population. Its `probability` is
`null`, with a reason. To build a verifier, supply a private JSON corpus with
`version`, `population`, `language`, `provenance` (`verified`, `attributed` or `synthetic`)
and `documents`. Each document also needs `author`, `conversation`, `topic`
and `genre` labels. Message studies also use stable `recipient` and `event`
identifiers for independently known addressees and shared events. Reserve
`verified` for independently supported author labels. A sent-folder or account
export can be evaluated as `attributed`. Verified message manifests require
an `author_reference` for each original and an `event_reference` for each
declared event. The references locate records for human inspection. Use stable, corpus-wide conversation IDs and confirmed
authorship labels. A byline describes a newspaper benchmark population.
Case sender labels alone do not verify authorship.

```sh
uv run --locked --env-file .env python manage.py train_pair_authorship CORPUS.json NEW_MODEL.json \
  --bundle-size 1 --max-false-match-rate 0.05
uv run --locked --env-file .env python manage.py compare_authorship --manifest PAIR.json \
  --model NEW_MODEL.json --population 'Declared population' --language English \
  --genres 'opinion column' 'opinion column' --independent-sources --format json
```

Use only trusted, locally prepared model artifacts. The artifact contains
corpus-derived 4-grams and writer prevalence summaries. Keep it within the
corpus's authorized scope. Pass `--reference-other-writers` only when the
training writers are a relevant, separate reference population. Otherwise
linguistic distinctiveness is reported as unknown.

The trainer assigns connected writers, conversations and copy-linked passages to
training, calibration or final evaluation before generating pairs. Sampling rotates
among writers and writer pairs, with same-topic negatives and cross-topic positives.
Each fit targets equal class counts before eligibility checks. Attempted pairs,
scored pairs, writers, dyads and abstentions are recorded for each partition.

Method selection uses two author-disjoint development folds **inside training**.
Each fold fits its own TF-IDF vocabulary, scaling and regularized logistic
regression. The predeclared method with the lowest mean development Brier score
wins, with simpler models winning ties. The training authors then fit the final
features and classifier. Separate calibration authors supply the sigmoid
calibrator and decision threshold. Set the false-match ceiling before the run
(default 5%). Among thresholds meeting that empirical limit, the trainer favors
higher sensitivity. A missing threshold or failed development folds prevents
qualification. The final authors evaluate the choices once. Results include
ROC-AUC, Brier, calibration bins, false matches, sensitivity and coverage, by
length and genre where measurable. Synthetic data exercises the code paths.

Train a separate artifact for each equal bundle size with `--bundle-size`
(1, 2, 4 or 8). Each training bundle uses distinct source groups within one topic
and genre. Confirm both independence and, for bundles, `--homogeneous-bundles`
at inference. Copy-linked or unmatched bundle sizes remain descriptive. Earlier
verification artifacts require retraining with the new method version.

To release probabilities, the final evaluation must support every genre and
length condition fixed on calibration authors. A message corpus also needs known
same-event negatives and different-recipient positives, with five of each in
both calibration and test. The in-scope writer-disjoint audit checks the same
false-match bound on known shared events and requires a true match across
recipients. Each condition needs both classes,
positive ranking and Brier skill, and an observed false-match rate within the
declared ceiling. For the prespecified scope, the report also checks exact
one-sided 95% limits on trials reusing no writer or source group within each
class. Qualification requires the upper false-match bound to meet the target and
observed sensitivity above zero. The uncertainty calculation assumes independently
sampled, representative writers. All-pair metrics can include several pairs from
one writer. A small number of writers can leave a wide uncertainty interval even
with many pairs. Absent comparable validation, `probability` remains `null`.
The [short-message benchmark](pair-authorship-benchmark.md) records measured
coverage, withheld probabilities, and the procedure for reviewed message labels.
The [study-chat benchmark](pair-authorship-study.md) examines writing from
participants paired by a research platform.

The calibration base rate is the observed same-author fraction of the sampled
calibration pairs. For a different declared base rate, use `--base-rate` with a
number strictly between zero and one. The JSON records the assumed and applied
rates, odds multiplier and decision threshold. This prior-odds adjustment
assumes the conditional feature distributions stay the same. It cannot repair
a genre, population or selection mismatch.

## Held-out newspaper benchmark

The Guardian benchmark used 80 complete bylined articles from 13 contributors
and two genres. The split contained 7 training, 3 calibration and 3 final
writers. All four methods saw the same 38 final pairs (19 per class).
These are measurements for newspaper bylines. [Guardian corpus description](https://huggingface.co/datasets/Efstathios/guardian_authorship)

| Held-out method | ROC-AUC | Brier | False matches | True matches |
| --- | ---: | ---: | ---: | ---: |
| Character 4-grams | .612 | .244 | 4/19 | 6/19 |
| + PPM | .690 | .243 | 5/19 | 11/19 |
| + style distance | .668 | .264 | 5/19 | 12/19 |
| + embeddings | .668 | .260 | 5/19 | 10/19 |

The character model's calibration threshold was .560 at the 50% sampled base
rate. Its occupied test bins averaged .534 (36 pairs) and .617 (two pairs).
The observed same-author fraction was .50 in each bin. The final false-match
rate of 4/19 exceeded the 5% calibration target. One independent negative dyad
was available for the writer-disjoint audit. This corpus did not qualify a model.

To reproduce the benchmark, download the corpus and model explicitly. The
preparation script verifies the original archive's SHA-256 before reading it.
The model snapshot is about 501 MB. The optional library runs in a separate uv
environment. Downloading a model sends no writing samples.

```sh
mkdir -p data/validation/pair-benchmark
curl -fLsS 'https://www.dropbox.com/s/lc5mje0owl9shms/Guardian.zip?dl=1' \
  -o data/validation/pair-benchmark/Guardian.zip
uv run --locked python scripts/prepare-guardian-authorship.py \
  data/validation/pair-benchmark/Guardian.zip > data/validation/pair-benchmark/corpus.json
revision=d7d0f5ca829316a8f5695e49dfce80b86db5e76c
uv run --locked --with sentence-transformers==6.3.0 hf download AnnaWegmann/Style-Embedding \
  --revision "$revision" --cache-dir data/validation/pair-benchmark/models
uv run --locked --with sentence-transformers==6.3.0 --env-file .env python manage.py \
  train_pair_authorship data/validation/pair-benchmark/corpus.json \
  data/validation/pair-benchmark/model.json --seed 1729 --max-pairs 200 \
  --embedding-revision "$revision" --embedding-directory \
  "data/validation/pair-benchmark/models/models--AnnaWegmann--Style-Embedding/snapshots/$revision" \
  > data/validation/pair-benchmark/evaluation.json
```

Use the same two embedding options and uv environment with `compare_authorship`
to score new writing locally. Training requires a new output filename.
