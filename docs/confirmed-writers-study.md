# Comparing known writers on supervised classroom drafts

**Defer relying on a lead to identify a writer** ([#124](https://github.com/aaronspindler/pandect/issues/124)).
On 12 whole drafts, [Find similar writers](analysis-communications.md#find-similar-writers)
named the wrong writer three times and the correct writer zero times. Removing
the correct writer's entire history produced the same three leads. All pointed
to one rival. A follow-up with 12 different writers produced one wrong lead in
each condition and no correct leads.

## What the comparisons showed

Each row contains 12 questions. **Search** gives correct / wrong / withheld
with the writer present. **Absent** gives false leads / withheld. **Sequence**
counts descriptive directions towards the writer / rival / neither. None met
the stricter support rule. **Pair** counts how often the same writer on another
topic beat a different writer on the same topic, separately for character
cosine, mean PPM and style distance. The rival won the remaining comparisons.

| Group | Usable words | Search v4 | Absent v4 | Sequence v1 | Pair v2 |
| --- | --- | --- | --- | --- | --- |
| First | 36 | 0 / 0 / 12 | 0 / 12 | 1 / 0 / 11 | 2, 3, 5 |
| First | 44 with copy | 0 / 0 / 12 | 0 / 12 | 4 / 0 / 8 | 3, 2, 5 |
| First | 88–104 whole | 0 / 3 / 9 | 3 / 9 | 1 / 1 / 10 | 2, 4, 5 |
| Follow-up | 36 | 0 / 0 / 12 | 0 / 12 | 1 / 1 / 10 | 2, 3, 6 |
| Follow-up | 44 with copy | 0 / 0 / 12 | 0 / 12 | 2 / 1 / 9 | 2, 0, 5 |
| Follow-up | 90–160 whole | 0 / 1 / 11 | 1 / 11 | 2 / 0 / 10 | 3, 2, 9 |

All methods lacked sufficient writing on all 12 **18-word** questions per
group. The longer searches were all rankable. On these, [quick comparison](analysis-communications.md#compare-a-pasted-writing-sample)
withheld every lead in both rosters because the top two distances were less
than one point apart. Every present search, quick comparison and sequence
missed the writer at the supported or unanimous level, including abstentions.
[Pair comparison](pair-authorship.md) made **no identity decisions** on either
group's 96 pairs. Of those, 24 had a short side and 12 shared the inserted
wording. The built-in English character vocabulary supplied measurements
without a calibrated model.

Every false lead concerned a party plan and depended on several reference
drafts. Omitting the rival's party plan broke unanimity each time, as did
omitting at least one other draft. Each omission changes the amount and
mix of writing, so this test cannot isolate the effect of topic.

On the 95-word question, 46.3% of words began with a capital.
The quick profiles measured 39.8% for the rival and 36.8% for the writer.
Short words were almost tied
(37.9%, 36.4%, 38.7% respectively). Search ranked the writer tenth despite
that resemblance. Tokenization separates punctuation from words and the
methods include English word lists. These features can lose information in
German. Reused drafts, prompts and rosters make the counts dependent.

## Evidence for composition

[DAKODA's Falko KanDeL L2 edition](https://dakoda.org/repository/fa-kand-l2/index.en.html)
credits Anke Lüdeling and Nina Vyatkina and lists the original and DAKODA
contributors. The [CC BY 3.0](https://creativecommons.org/licenses/by/3.0/)
research material was selected, recoded and shortened for these tests.
[Vyatkina 2012, Writing Conditions and Table 1](https://kuscholarworks.ku.edu/server/api/core/bitstreams/62cd0409-3471-4f46-8332-48171798d557/content)
describes the fall 2008 German personal narratives. Learners typed in
supervised 50-minute lab classes and submitted through the course system.
The study excluded makeup essays. It reports access to instructors and online
dictionaries despite the broader account of restricted references in
[Vyatkina 2016, §§2.3–2.4](https://hdl.handle.net/1808/26558), which documents
consent, anonymization and the first cohort's 504 drafts.

We relied on the supervised collection and single-participant submission
records for authorship. We did not witness individual sessions or establish
that writing was unaided. The [earlier benchmarks](conversation-writer-ranking-benchmark.md)
used account or participant labels. Neither those labels nor the
[generated controls](writing-comparisons-study.md) confirm human composition.

## Protocol and exclusions

- Three of 504 XMI files lacked structured metadata. Another 319 were outside
  tasks 6–10. The remaining 182 were single-participant, time-limited German
  narratives. The task numbers, original prompts and dates matched party
  planning, last weekend, personal traits or human life, home town and
  travel (September 10, October 10 and 22, November 5 and 12).
  Counts of 40, 40, 29, 38 and 35 matched Table 1. We ignored inconsistent
  `task_title` labels.
- Of 42 writers, 25 completed all five tasks. We sorted them by SHA-256 of
  the original learner key, took the first 12 and alternated holding out
  task 6 or 7. Task 8 offered two prompts and served only as background
  reference writing, outside the same-topic pairs. The repeated rival
  prompted a follow-up on the next 12, leaving one unused.
  All writers were outside model fitting and threshold selection.
  No tuning took place.
- The other four drafts per writer formed references. Each draft was a
  separate context. No context or copy group crossed panels or linked a
  question to a reference. Automatic rules marked five quotation spans
  in the first group and six in the second. Two task 8 references in the
  second group shared wording. Search excluded both when both writers were
  present. Insertions added the rival's first eight contiguous usable words
  to the 36-word prefix. Quick, sequence and search kept those words
  in the question and dropped the source reference. Treat this as a constructed copy test.
- We used the [benchmark scorer](../scripts/evaluate_conversation_writer_ranking.py)
  with local originals and no roster names. Both search and quick compared
  all 12 writers, then reran without the writer's four references. [Compare two writers](analysis-communications.md#compare-two-writers)
  used the known writer and the next writer cyclically with a same-topic
  reference. We split the draft or prefix halfway by word count, before
  appending any copy. These simulated message boundaries supply no dated
  test periods from the same conversation. Pairs used the first eligible
  reference per side in source-ID order, cross-topic for the writer and
  same-topic for that rival.
- Before scoring we required at least one correct lead when present and no
  wrong or absent leads at that length to justify further validation.
  No method qualified. Field use needs separate evidence on representative
  conversations, channels, languages, audiences and absent writers.
  Keep the [pairwise qualification rules](pair-authorship.md#training-and-probability).

## Reproduce offline

Download the [XMI archive](https://dakoda.org/data/repo/open/FA-KAND-L2/FA-KAND-L2_xmi.zip)
separately to `data/confirmed-writers/FA-KAND-L2_xmi.zip`. Use Python 3.14.9,
the locked dependencies and a [validation configuration](validation.md#local-checks).
The comparison code was evaluated at revision `c1b4b928`.
Keep the archive, manifests and reports private. This recipe reads only
the original tokenized `ctok` text. Corrected versions are excluded.
Redirect one JSON manifest of at most 2 MiB to the evaluator's standard input.

```sh
umask 077
d=data/confirmed-writers
uv run --locked --offline python - "$d" <<'PY'
import hashlib, json, sys, xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path
from zipfile import ZipFile

d = Path(sys.argv[1])
version = "0ee07cf5ddc8c6d9b439e86a4828a12277264122f2d03e2a71d01ace9f5ca48d"
drafts = defaultdict(dict)
with (d / "FA-KAND-L2_xmi.zip").open("rb") as source:
    if hashlib.file_digest(source, "sha256").hexdigest() != version:
        raise SystemExit("Wrong archive")
    with ZipFile(source) as archive:
        for entry in archive.infolist():
            if not entry.filename.endswith(".xmi"):
                continue
            raw = archive.read(entry)
            tree = ET.fromstring(raw)
            field = tree.find("{*}MetaDataStringField[@key='structured_metadata']")
            if field is None:
                continue
            meta = json.loads(field.get("value"))
            n = int(meta["text"]["text_longitudinalOrder"])
            if 6 <= n <= 10:
                writer, = meta["learner"]["learner_id_orig"]
                text = tree.find("{*}Sofa[@sofaID='ctok']").get("sofaString")
                drafts[writer][n] = (text, hashlib.sha256(raw).hexdigest())

writers = sorted((w for w in drafts if len(drafts[w]) == 5),
                 key=lambda w: hashlib.sha256(w.encode()).digest())
for name, panel in [("first", writers[:12]), ("repeat", writers[12:24])]:
    docs = []
    for i, w in enumerate(panel):
        author = f"w{i+1:02}"
        for n in range(6, 11):
            text, ref = drafts[w][n]
            key = f"{author}-{n:02}"
            docs.append(dict(id=key, author=author, author_reference=ref,
                conversation=key, topic=str(n), genre="learner narrative",
                role="question" if n == 6 + i % 2 else "reference", text=text))
    data = dict(population="FA-KAND-L2 2008", language="German", channel="classroom",
                version=version, provenance="verified", documents=docs)
    (d / f"{name}.json").write_text(json.dumps(data, sort_keys=True) + "\n")
PY
for panel in first repeat; do
  uv run --locked --offline --env-file .env python -m scripts.evaluate_confirmed_writers \
    < "$d/$panel.json" > "$d/$panel-report.json"
  python3 - "$d/$panel-report.json" <<'PY'
import json, sys
report = json.load(open(sys.argv[1]))
print(report["sha256"], json.dumps(report["counts"], indent=2))
PY
done
```

The [evaluator](../scripts/evaluate_confirmed_writers.py) forces test settings
and air-gap mode. SHA-256 of sorted-key JSON before the final newline was
`b29bb5ccf864b9e95d4f6ea7136c2332690e046174b9dcb9fa3f55cfd67c86cf` and
`feaad779df9f74e14b1caaa7719ca72092a557c9d54e41fe06945ee4d467b52c`
respectively. Each manifest binds source IDs to archive and member hashes.
Read each trial against its own manifest. The report includes ordered
references, source and sample hashes, sequence split, copy ranges, exclusions,
method versions, distances, reasons and pair observations with zero-based,
end-exclusive character offsets. No prose from the drafts is exported.
Python hash seeds 1 and 29 gave byte-identical reports for each group.

This study creates no case data or person links. Quick and sequence pastes
remain temporary. [Saved searches](analysis-communications.md#find-similar-writers)
still disclose retention of the exact paste.
