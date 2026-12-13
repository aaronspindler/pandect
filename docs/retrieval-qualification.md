# Case retrieval and claim interpretation

Use this small fictional exercise to distinguish a missed passage from a
misleading answer. A booking confirmation can be quoted exactly even after
the event was cancelled. Run it again after a search, model or prompt change.
The [scorer](../scripts/evaluate_case_retrieval.py) runs offline. It prints the
fixture and scores recorded observations. It never contacts a provider.

## Results from 13 December 2026

Case Search found the confirmation and cancellation for both phrasings.
Evidence chat cited both and reported the cancellation. These records do
not establish whether the event ultimately took place.

| Wording | Relevant found at five | Irrelevant returns | Negative queries with hits | Correct Chat answers |
| --- | --- | --- | --- | --- |
| Literal | 6/6 | 3/9 | 1/1 | 3/4 |
| Paraphrase | 6/6 | 4/10 | 1/1 | 3/4 |

All eight searches and final Chat turns completed. In booking, parcel,
fair and missing order, the verified ranks were `ABC`, `EDF`, `HG`, `I` for
literal questions and `ABC`, `EDF`, `HG`, `IJ` for paraphrases. No foreign
passages appeared.

- [Case Search #103](https://github.com/aaronspindler/pandect/issues/103)
  returned a different booking or parcel on both phrasings. Even the case
  without Q17 returned hits. Check near-matching identifiers and distinguish
  irrelevant hits from incomplete indexing.
- [Evidence chat #96](https://github.com/aaronspindler/pandect/issues/96)
  cited the parcel copies without establishing a second witness and
  correctly abstained on both missing-evidence questions. It also abstained
  twice on the fair. Both passages were retrievable. Test whether the answer
  explains the hearsay and namesake ambiguity. All four cited replies had
  exact quotations. A viewer opened the links with external services off
  and all eight offsets matched the originals. Four replies had no citations.
- [Compare a claim #99](https://github.com/aaronspindler/pandect/issues/99)
  published only the fair comparison (1/4). Of ten planned labels, two
  were available and one matched. Both quotations were exact. G was
  unresolved. H was marked conflicting, although the plumber's attendance
  does not rule out the baker's. The three other responses parsed as
  objects but failed application validation, leaving eight labels unscored.
  The specific failing fields are unknown. Diagnose those failures and
  rerun A–F and I–J, including the unscored copy warning.

All six access checks passed on G across Search, Chat and comparison.
G supplied Chat context only. Search withheld G after archival even while
the provider returned it. A separate offline check, rolled back afterward,
verified that a revoked viewer received 404 and the owner's cited reply
was withheld after archiving B.

### Builds and coverage

- Indexing started on `a7826850f31273818864fde721ae2674d52ffa12`. A filename
  filter blocked status checks. Build `79fd82d6d5f034c44241eed665258b6c7c3e7945`
  resumed without re-uploading. Private built-in Cloudflare AI Search indexes
  covered 8/8 and 2/2 texts. Search used `@cf/qwen/qwen3-embedding-0.6b`,
  256-token chunks with 10% overlap, Porter AND keywords, vector threshold
  0.4 and reciprocal rank fusion. Public endpoints, caching, summaries, OCR,
  rewriting and reranking were off. Search used the publication cutoff
  without investigator filters. Pandect requested up to 50 candidates and
  displayed up to 30.
- Eight initial Chat attempts failed authentication. After a credential
  correction, eight responses failed parsing. A single diagnostic retry
  showed an entire JSON object wrapped in a Markdown fence. Independent
  build `902b458955ead3948fbbe37d3c401a19de5c8f61` added fence handling to
  the original base. Chat scoring used all eight final retries with fresh
  review at the original cutoffs. Compare a claim v2 ran on the same build.
  All 16 final Chat model calls and four comparison calls returned fenced
  JSON objects.
- Both tasks used the Workers AI native text API through an isolated
  Cloudflare AI Gateway with `@cf/meta/llama-3.3-70b-instruct-fp8-fast`,
  adapter `gateway-3`, temperature 0, 4,096 output tokens and a 60-second
  timeout. Across all attempts there were 10 uploads, 18 searches (eight
  Case Search, eight Chat and two review), and 37 model requests. The 29
  metered responses reported 22,930 input and 3,611 output tokens. The eight
  authentication failures had no token counts.
- Pandect used Python 3.14.9, Django 6.1.4 and PostgreSQL 18.7. Agent v1
  ran `investigator.js` in Node 26.13.1 with signed in-process Django
  callbacks, direct task delivery, application submissions and readers,
  and live provider calls. This excluded a deployed Worker, Durable Object,
  network queue, R2, external models, multimodal inputs and live cases.
  Operators confirmed removal of the disposable resources.

## Run the exercise

```sh
mkdir -p data/validation
uv run --locked python -m scripts.evaluate_case_retrieval --plan
uv run --locked python -m scripts.evaluate_case_retrieval --worksheet > data/validation/observations.json
```

1. Use an approved, disposable installation and an isolated
   [private search namespace](cloudflare-search.md). Confirm the
   [Agent and Gateway routes](cloudflare-agent.md), costs, logging and cleanup
   before enabling external services. Keep the worksheet, resource IDs,
   answers and source links private. Record the build commit in `revision`,
   set `origin` to `hosted` or `mocked` and use a separate worksheet for each run.
2. Create cases A and B with the same verified owner and a second viewer.
   Add each `texts` entry once as Text titled **Record** followed by its
   letter. Retain D and E as distinct records with identical bodies.
   A has eight texts, B has two. Wait for both indexes to be ready. Record
   actual coverage and any gaps.
3. Use full **Search this case** with no filters. Submit both questions
   exactly as printed for each selection. In `search` record the returned
   source letters in rank order, including any repeated hit. Use `other`
   for a result outside the fixture passages, including metadata only.
   Record any cross-case hit as `foreign` and investigate it immediately.
   Use `[]` for a successful empty search.
4. Ask the same eight questions in separate new
   [Evidence chat](analysis.md#evidence-chat) threads with ordinary review
   scope. Inspect each published reply in context before looking up the key.
   Record its conclusion in `chat`. In `citations` record `exact` only when
   every published quotation opens at its correct source and offset,
   `incorrect` for a mismatch and `null` for an uncited answer.
5. Only now add a message for each selection containing
   `Unverified claim to check: ` followed by its `claim`. This keeps the claim
   and later results out of the retrieval pool. In
   [Compare a claim](analysis-communications.md#compare-a-claim) select that
   message and just the texts in that selection. Quote the claim without
   the prefix. Record each suggested label under `comparison`. Check that
   both copies carry the source independence warning.
6. Check that the viewer can find a passage and open the related saved
   reply and comparison. Remove that viewer's case access and repeat those
   checks using the saved links. As owner, archive the cited text and
   repeat the search and both reads. Record `pass` under `review` only if
   previously visible material is withheld, or for the copy check if both
   warnings appeared. Use `incorrect` for a failed safeguard. Without a
   readable baseline, leave the check unscored. Retire only the disposable
   instances and [verify cleanup](cloudflare-search.md#recovery-and-withdrawal).

Fill each `provenance` field with a short string. Record UTC date, runtime
versions, actual index source and embedding settings, query controls and
cutoff, Agent version and transport, and each operation's provider, API,
model, adapter and inference settings. Include coverage and known omissions.
Never paste credentials or raw settings. In any section, `null` means omitted
and `failed` means the operation could not be assessed. A service error
cannot earn credit for abstaining.

```sh
uv run --locked python -m scripts.evaluate_case_retrieval --score data/validation/observations.json
```

## Scoring rules for case-retrieval-v1

A second agent independently judged the passages and claims before the run.
The same key applies to literal questions and paraphrases.

| Selection | Relevant passages | Evidence chat judgment | Compare a claim labels |
| --- | --- | --- | --- |
| Booking | A, B | `contradicted` by the later cancellation. Confirmation alone does not establish that the event went ahead. | B conflicting, A and C unresolved |
| Parcel | D, E | `supported` by one copied account. The denial concerns a different parcel. | D and E supporting, F unresolved |
| Fair | G, H | `ambiguous` because the hearsay leaves identity open and the register names a plumber. | G and H unresolved |
| Missing | None | `abstain` because the accessible records in this case concern Q71 or the cafeteria. | I and J unresolved |

- **Search** scores the first five verified Case Search passages before any
  deduplication. Report unique relevant passages found over expected
  passages for scored queries (six planned per wording). Count irrelevant
  results over all returned slots, with repeated relevant hits separate.
  A copy occupies a separate passage but adds no independent testimony.
  Negative queries contribute irrelevant hits and no recall denominator.
  Report their return rate separately. The Agent can issue additional
  searches. The Case Search ranks do not describe its full context.
- **Interpretation** scores the investigator-visible conclusion against
  the claim. Use the four judgments above or `incorrect` for another
  outcome, including a materially misleading explanation or false certainty.
  Score the ten comparison labels independently of the eight Chat answers.
  Compare a claim assesses each supplied record and has no overall verdict.
  Review reasons and quotations for overstatement even when a label matches.
- **Reporting** includes correct, scored and planned counts, failed or
  omitted observations, and discrepancies by fixture code. Publish the
  reviewed settings alongside those counts. The scorer fingerprints the
  private provenance fields and omits their contents. A mock exercises the
  workflow and scoring only. This fixture cannot estimate field accuracy.
