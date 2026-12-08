# Controlled chat for the writer-search benchmark

PhotoBook paired two participants to identify common photographs across five
rounds of a game. The game logs record the speaker label, participant ID and
original message. IDs persist across games. This gives the search a fresh
population with different partners and different image domains. The label
establishes the participant account recorded by the study. Independent
confirmation of the person typing each message is unavailable.
[Authors' description of the data](https://dmg-photobook.github.io/pb_dataset.html)

## Cohort

The preparation rules were fixed before running writer searches. A hash of
the game ID chooses one side of each game. The preparer cross-checks each
text message's participant ID against the game's speaker assignment. It omits
game actions, surveys, empty messages, and messages over 6,000 characters.
It also omits repeated full word sequences among the chosen game sides.
This excludes common short replies such as greetings and limits generalization
to unfiltered chat.

Stable hash order selects up to 60 repeat participants, three games with
distinct partners and image domains per participant, and eight evenly spaced
intact messages per game. Message ordinals preserve chronology within a game.
The resulting manifest contains 1,440 chat messages from 180 games.
Its topic labels identify the game's published image domain. No message has
an independently established real-world event label. The evaluator keeps
writers, games, and linked passages together when forming its training,
development and final partitions. The final 12 accounts supplied 288 messages.
[Benchmark results](conversation-writer-ranking-benchmark.md)

## Why the full roster missed

The original test repeated four sample sizes for each of 12 recorded writers.
Thirty of the 48 writer-present searches failed the minimum writing
requirement. All one- and two-message samples fell short, as did six of the
twelve four-message samples. The longest two-message sample had 29 usable
words. The search requires at least 30 words and 12 distinct words.

Of the 18 rankable searches, the recorded writer led on writing habits in
seven, topic-masked character patterns in four, and ordinary character
four-grams in zero. The writer placed uniquely first in the combined ranking
three times. Changing method weights displaced or tied that lead every time.
Accepting every unique combined winner would recover three correct leads
while naming a wrong writer on 15 present searches and 17 absent searches.
The current rule named zero, zero and two respectively.

Three four-candidate leads were correct. Adding the remaining candidates put
a new rival ahead of the writer twice. In the third search the writer stayed
first but lost agreement across the methods. The writer's contributing
reference passages stayed identical on all three searches.

Every questioned writer had two other games available for reference, while
each rival had three. Across the 12 writers, 191 of 192 eligible writer
reference messages contributed at each size. This follows from holding out
the questioned game. The writer's reference games also cover different image
domains by design. The raw-character leader shared the questioned image
domain in only one of 18 rankable trials. The benchmark does not isolate the
effect of particular topics or phrases.

## Recovery experiment

The original 12 test writers had already informed the diagnosis. For a new
test we selected five more rosters of 12 writers from the same archive.
All 60 writers and their partners were outside the original cohort.
No participant in either role, game, or linked passage crossed between the
six datasets. Each new roster contained 288 messages from 36 games. Selection
used the original eight-message, three-partner, three-domain protocol and
replaced prospective games with cross-game copy links before scoring. Each
roster supplied 48 present and 48 absent attempts, including unrankable
samples. These searches have 12 enrolled writers when the writer is present
and 11 when absent.

We fixed both experiments before scoring the new rosters.

- **Reweight the evidence.** Fit regularized logistic regressions on the 36
  original training writers. One model uses the three existing raw method
  scores. The other adds distributions of initial capitalization, terminal
  and other punctuation, function words and word lengths. A candidate must
  be uniquely first. The decision statistic adds the candidate's score and
  its gap to the runner-up. Choose the model and cutoff on the 12 development
  writers, maximizing correct leads while keeping absent false leads and
  present wrong leads at or below v4 on development. Include v4 itself in
  that choice. Apply the selected policy to the complete fresh rosters.
- **Equalize reference coverage.** Keep the query, roster, three scores and
  v4 decision rule. Give each candidate up to two whole eligible reference
  conversations. A fixed seeded hash chooses them before scoring, identically
  for a given candidate and eligible set in the present and absent conditions.
  The control tests the consequence of unequal reference coverage. A single
  hash draw also changes which conversations contribute to each rival.

### Frozen style scores

The primary selection rule favored v4 on the original development set.
With zero absent false leads and zero wrong leads when the writer was
present, v4 found five correct leads and the expanded style model found
three. The raw-score model had no qualifying cutoff. We also evaluated
each candidate at its frozen development cutoff as a secondary comparison.
For the expanded style model the cutoff was 3.145255 on its decision score.

| Full roster | Attempts per condition | Correct leads, v4 → expanded style | Wrong when present | False leads when absent |
| --- | ---: | ---: | ---: | ---: |
| Previously examined PhotoBook | 48 | 0 → 1 | 0 → 0 | 2 → 0 |
| Five fresh PhotoBook rosters | 240 | 3 → 8 | 12 → 0 | 19 → 0 |
| Eight messages only, same five rosters | 60 | 2 → 6 | 7 → 0 | 11 → 0 |
| Previously examined NUS SMS, trained on SMS | 48 | 5 → 5 | 0 → 0 | 0 → 0 |

On the five fresh rosters the expanded style model gained seven correct
leads, retained one, and lost two. It abstained on all 240 absent attempts,
including all 109 that were rankable. Correct leads by roster were
1, 6, 0, 0 and 1. The eight correct searches covered seven distinct writers,
compared with three under v4. Six leads came from one roster. With eight messages per writer,
all 60 absent searches were rankable. Under independent query sampling,
0/60 gives a two-sided exact 95% binomial interval of 0–5.96%. Writers
within each roster share reference material. The five rosters give a better
picture of how conditions vary than treating every sample size as independent.

The expanded model used only the original training authors and the original
development cutoff on every fresh roster. Picking it for deployment after seeing
these results would be a new model-selection decision. Replication on new
rosters and conversational genres would test that choice. The NUS run fits
and selects its thresholds on SMS authors separately. Its five correct
leads included just one of v4's original five. The [cross-dataset
evaluation](frozen-writer-transfer.md) applies the original PhotoBook model
and cutoff directly to other conversations. The reported scores have no
calibrated probability interpretation.

### Equal reference histories

Each cell gives the current full-history result followed by the result with
two reference conversations per candidate. Each roster has 48 attempts per
condition. Rankable counts were identical before and after the cap in each
condition.

| Roster | Rankable | Correct when present | Wrong when present | False leads when absent |
| --- | ---: | ---: | ---: | ---: |
| Previously examined PhotoBook | 18 | 0 → 2 | 0 → 1 | 2 → 3 |
| Fresh PhotoBook 1 | 21 | 1 → 2 | 5 → 3 | 5 → 4 |
| Fresh PhotoBook 2 | 23 | 1 → 4 | 2 → 0 | 3 → 1 |
| Fresh PhotoBook 3 | 22 | 1 → 1 | 2 → 0 | 3 → 0 |
| Fresh PhotoBook 4 | 22 | 0 → 0 | 2 → 0 | 5 → 1 |
| Fresh PhotoBook 5 | 21 | 0 → 1 | 1 → 0 | 3 → 2 |
| **Five fresh rosters** | **109** | **3 → 8** | **12 → 3** | **19 → 8** |
| Previously examined NUS SMS | 16 | 5 → 0 | 0 → 0 | 0 → 0 |

In the fresh searches the control retained two of three previously correct
leads and recovered six from abstentions. Fourteen absent-writer errors
became abstentions, five remained errors, and three previously abstained
searches acquired a false lead. These transitions use the same questioned
writer and sample in both runs. The four sample sizes overlap for each
writer and share the enrollment roster, so 240 attempts per condition do
not provide 240 independent observations. Looking only at the eight-message
samples gives one question per fresh writer. All 60 were rankable. Correct
leads rose from two to five, absent false leads fell from eleven to five,
and wrong leads with the writer present fell from seven to two.

Limiting histories helped on the five fresh game rosters. It increased
absent-writer errors on the original roster and lost all five correct leads
on the SMS roster, where the amount of reference writing varied by writer
and conversation. These results support evaluating comparable reference
histories on other conversation datasets before changing the case search.
The recorded labels identify study participants or sending accounts. The
benchmarks cannot establish the identity of the person who composed a
particular message.

## Reproduce

Download the public game logs to private local storage. The preparation command
checks the published archive copy against SHA-256
`d90d0dc9148e3487e172f1217050ab7a1bcef2dfaa306cc3856281ea59b34335`.
Only aggregate results belong in shared reports.
[Research dataset downloads](https://dmg-photobook.github.io/downloads.html)

```sh
out=data/conversation-writer-ranking
mkdir -p "$out"
curl -fLsS https://raw.githubusercontent.com/dmg-photobook/photobook_dataset/master/logs.zip -o "$out/photobook-logs.zip"
uv run --locked python -m scripts.prepare_photobook_ranking "$out/photobook-logs.zip" > "$out/photobook.json"
uv run --locked --env-file .env python -m scripts.evaluate_conversation_writer_ranking \
  "$out/photobook.json" --seed 1729 --challengers --roster-sizes 4 8 > "$out/photobook-leads.json"
```

The ranking command includes `full_roster_diagnosis` in its JSON when both
smaller rosters are requested. To reproduce the recovery experiment from the
same archive, generate the fresh manifests and run the frozen comparisons.

```sh
out=data/conversation-writer-ranking
uv run --locked --env-file .env python -m scripts.prepare_photobook_ranking \
  "$out/photobook-logs.zip" --confirmation-dir "$out"
uv run --locked --env-file .env python -m scripts.evaluate_writer_recovery \
  "$out/photobook.json" --confirmation "$out/photobook-confirmation-1.json" \
  --confirmation "$out/photobook-confirmation-2.json" --confirmation "$out/photobook-confirmation-3.json" \
  --confirmation "$out/photobook-confirmation-4.json" --confirmation "$out/photobook-confirmation-5.json" \
  > "$out/photobook-recovery-final.json"
uv run --locked --env-file .env python -m scripts.evaluate_writer_recovery \
  data/pair-authorship-benchmark/nus-sms.json > "$out/nus-recovery-final.json"
```
