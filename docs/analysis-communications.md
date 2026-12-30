# Text, writing, and conversation analysis

Pandect keeps analysis runs, source selections, parameters, results and reviews
in the case. Rerunning a method or reviewing a suggestion leaves originals,
transcripts and links recorded in the source unchanged.

- Start an import from [CSV](#message-csv-imports), [HTML](#message-html-imports),
  [Instagram](#instagram-message-imports) or [screenshots](#message-screenshot-imports).
  For call records, see [call history CSV](evidence.md#call-history-csv-import).
- [Read a conversation](evidence.md#reading-conversations), review
  [daily reports](#daily-conversation-analysis) or inspect
  [sessions and interaction](#conversation-sessions-and-interaction).
- Check [suggested relationships](#suggest-narrative-relationships) or
  [automatic message leads](#automatic-message-leads),
  [compare a claim](#compare-a-claim) or [describe writing](#descriptive-writing-profiles).
- [Compare two writing samples](#pairwise-authorship-comparison),
  [compare two writers](#compare-two-writers) or
  [find similar writers](#find-similar-writers). See the
  [benchmark index](README.md#writing-analysis-and-benchmarks) for evaluation limits.

## Supported text operations

**Extract identifiers and dates** (`entities`) retains email addresses, phone
numbers, HTTP(S) URLs, bare domains, dates, amounts with currency markers,
patterned identifiers and coordinates with their original spans. Phone country, ambiguous dates/currency symbols, ownership, names and free
addresses remain unresolved. Host/email-domain normalization preserves URL paths
and email local parts. Version 2 also identifies the literal relative dates
“today”, “yesterday” and “tomorrow” with exact offsets. Their reference date
remains unresolved in [Chronology](chronology.md). No AI credentials are needed.
Version 4 scans for phone numbers outside recognized dates and valid coordinate
pairs, including when a phone immediately follows a date. Dotted and hyphenated
international numbers remain eligible. A date-shaped fragment inside a longer
hyphenated number stays part of the number. Whole-number coordinate pairs
need an explicit GPS or coordinate cue. The saved run retains dates and
amounts. Chronology also shows date mentions.

Version 5 adds “next” with a full English weekday and marks explicit ISO-dated
corrections. These occurrences retain a digest of the exact text used by
[date review](chronology.md#review-possible-event-dates). Investigators compare
the source clock and a separately selected correction locally. The extraction
itself never chooses a date.

Version 6 keeps CVE-shaped identifiers separate from phone numbers. For example,
`CVE-2099-00000 202-555-0100` gives one identifier and one phone, each with its
own source span. Only an identifier matching `CVE-` (any case), four digits,
a hyphen and at least four more digits gets this treatment. The check runs
locally and does not verify registration. Earlier results can contain a phone
match inside the identifier or miss an adjacent number. Rerun the check to
get new spans while preserving the earlier results and reviews.

Bare domains allow ASCII labels up to 63 characters, 253 overall, and the
[conservative suffix allowlist](../text/analysis/deterministic.py), excluding file
extensions/dotted prose. Other suffixes and IDNs are unsupported. Domains inside
emails and URLs are excluded, including domains in query parameters. Balanced
URL delimiters stay in the source span. No DNS lookup or navigation occurs.
Inputs are retained Text/messages, identified call transcripts and selected
completed extractions, with identifiable result versions. Versions 1–3 could
misread coordinates as phones, miss phones beside dates or misread URLs and
domains. Findings and repeated identifiers flag affected candidate types.
These older phone, URL and domain candidates stay available for review and
do not count towards the cross-source ranking boost. On earlier runs,
**Run again with current rules** starts a separate check. Earlier results and
reviews stay in history.

**Find repeated wording** (`copied_text` version 2) allows 50 sources,
100,000 total characters and 5,000 tokens per source. Words and runs of digits count as tokens. Each of at least
two sources must reach the minimum length, normally eight tokens
(`minimum_words` accepts 5–30). The report counts eligible and compared pairs.
The longest exact run ignores case, punctuation and whitespace. Equal-length
ties use the earliest start in the lexically first source text, then the
earliest start in the other. Displayed spans preserve both originals.

Whole-text alignment is twice the length of the longest common ordered token
subsequence divided by both token counts combined. Without an exact run,
alignment of at least 85% can suggest lightly edited wording when both sources
have at most 1,000 tokens. Pandect keeps up to 200 matched pairs in stable
source order and marks the result partial if that limit leaves any eligible
pairs unchecked. Quotations, templates and copied exports can explain matches.
Review the passages before excluding them from style comparisons. For
longer pairs, [check source independence](analysis.md#check-source-independence).

**Inspect keywords and topics** (`text_topics`) counts keywords locally when
`include_summary` is false. Otherwise it also requests cited topics and short
summaries from a model. The saved report explains the language limits of
English stop words.

**Suggest claims and commitments** (`content_events`) uses a model to propose
attributed claims, plans, commitments, cancellations, reported events,
corrections and possible question-and-answer pairs. Calls with only metadata
supply no speech.

The shared cited model requests send the text, ID and type of each input, with a speaker
attribution label. Message inputs also include reported sender and recipient
UUIDs and the recorded event time when present. An imported date without a
time is sent separately as a calendar date. Claim comparisons preserve that
precision in saved results. Explicit midnight remains a time. Pandect resolves display names
locally. Automatic requests can include bounded relevant case history as
described under [message import analysis](#message-csv-imports).

Topic and claim requests allow up to 128,000 selected characters. These checks
use a [configured Cloudflare route](analysis.md#external-ai-configuration)
when the case allows external services. Empty text yields insufficient evidence. See
[citation validation](#conversation-sessions-and-interaction).

### Long documents and literal differences

[Check source independence](analysis.md#check-source-independence) version 2
uses `passage-rules-v3`. It checks all eligible pairs among two to eight
chosen originals. The ordinary **Find repeated wording** limit still applies
to that separate, larger selection.

The ordered check retains one bit per token pair for the current alignment,
up to 5,000 × 5,000 bits (about 3 MiB before object overhead). It traces one
longest common subsequence. A repeated phrase may fit several positions.
Within that alignment, unchanged literal words and numbers separate the
differences. The check keeps original case, spaces, punctuation, currency
and units. It shows an insertion or deletion with an empty range on one
side. The highlighted text can include adjacent edits.

- At 85% alignment or higher, compare both whole texts. The source citation
  marks the longest continuous match, which may be shorter than eight words.
- Below 85%, compare only the longest shared run of at least eight tokens
  and its adjacent punctuation. The difference count says nothing about the
  rest of the two texts.
- Each pair can have up to 5,001 ranges of differences. The review shows ten
  at a time. The worker checks a ten-second budget during the comparison
  and withholds the report if the check times out.

In a local trial, eleven invented pairs shared an account and six did not.
Replacing every seventh token left about 86% in order. The earlier checks
found the 700-token pair and missed the 1,400- and 5,000-token pairs.
The new comparison found all three and showed 100, 200 and 714 changes
respectively. All methods surfaced a shared template and a stock phrase.
Both deserve passage review, and either would mislead a reviewer who
counted it as whole-account reuse. None surfaced the reversed or unrelated
controls. The number of pairs to inspect rose from eleven to thirteen.
These counts measure review volume on the fixtures, not human review time
or accuracy on case records.

Across 28 pairs of 5,000-token sources, four synthetic workloads took
0.3–1.5 seconds each in local median runs. Changing punctuation after every
word produced 140,000 differences and about 40 MiB of peak Python allocations
during comparison. These measurements exclude database and export overhead.
At this selection size every pair can be checked directly. An approximate
index could omit pairs and would need separate access and deletion checks.
See the [generated comparisons](../core/analysis/tests/test_long_wording.py)
and [review and retry checks](../core/analysis/tests/test_source_dependence.py).

### Suggest narrative relationships

**Suggest narrative relationships** (`narrative_relationships`) sends a source
ID and a passage to the configured text model. Pandect checks up to 24
overlapping passages of at most 8,000 characters each. It verifies that the
quotation matches the given position and contains both names or terms.
A suggestion can describe a report, hearsay, a denial or an uncertain claim.
Read the qualification before treating a connection as a lead.

A passage limit or an invalid quotation can leave partial coverage.
[Review the suggestions](analysis.md#narrative-relationships) alongside the
originals. Matching words alone establish neither identity nor an event.

## Automatic message leads

The case owner can enable automatic message lead scans in **Case settings →
Conversation reporting**. When external services are available, Pandect checks
eligible existing and newly retained messages in the background. The configured
model receives message text, reported times, and participant references.
**Processing** shows the scan and its individual checks.

- A **possible conflict** compares two direct messages from the same recorded
  sender to different known individual recipients. They may have been sent
  close together or describe the same period in messages sent days apart.
  Open both quotations in their conversations to check the account, timing,
  corrections and attribution.
- Direct and group messages can suggest an explicit request for secrecy,
  coordination or a request to switch channels. A group post such as “Don’t
  tell Morgan” can surface on its own. It identifies the recorded group and
  does not establish which members read the post. “Call me instead” remains
  visible as a lower-priority hint even when the purpose is unknown.

Each request focuses on one original and uses up to 32 messages and 32,000
characters in total. The selector considers nearby conversation context,
direct accounts sent within four hours, and possible references to a common
period within a 31-day window on either side of the focus message. For the
period comparison, Pandect looks at the 128 most recently retained eligible
accounts in that window and selects up to 12. The wording search uses English
weekdays, relative dates, clock expressions and ISO dates. It interprets a
relative date against the day reported for the message that contains it.
Source and size limits can omit relevant messages. The saved run records its
selection and the model suggestions cite exact text. A matching quotation
confirms the wording. The investigator evaluates its meaning.

Completed checks retain the messages available at the time. Restoring an
older message can queue its own missing check. Later messages that already
completed analysis keep their original comparison sets. **Run again** can
repeat a saved check. If an archived comparison caused a check to fail,
**Start another run with active messages** selects current comparisons for the
same active focus and preserves the failed attempt.

## Compare a claim

Open **Case overview → Analyze evidence → Compare a claim**.
Choose the message or call transcript with the statement and one to five other
active text sources. Comparison evidence can include retained text, messages,
supplied call transcripts, or exact versions of saved text extractions and
transcripts. Select the claim source and copy its exact wording. Include enough
context to identify one occurrence if the wording repeats. The comparison
accepts up to 12,000 characters across the selection and up to 1,000 characters
for the claim. Runtime limits can require a smaller selection.

**Back to evidence selection** restores the search and available selections.
**Choose from all case evidence** broadens the search when the starting record
needs an extraction. **Cancel** and the result's **Back to evidence** restore
the starting evidence and filters when available.

Open the message link under **Source claim** to read the selected words in
context. Pandect highlights them when the saved range and quotation match the
original message.

The queued comparison retains the original claim, exact source versions and
quotations, matching checksum warnings and potentially supporting, conflicting
or unresolved suggestions. Review attribution, dates, negation, cancellation
and missing context in the originals. Different hashes leave source independence
unresolved. Owners and editors queue work. Current viewers can inspect available
results. Archived or unavailable inputs stop processing and withhold saved
results. Processing provides retry and download controls.

Version 3 asks the model to leave namesakes, unrelated identifiers and
ambiguous references unresolved. An earlier plan or confirmation alone cannot
settle what happened later. A conflict requires incompatible accounts of the
same subject, event and time.

Pandect locates unique quotations in the selected text. Repeated quotations
require an exact character offset. An incorrect offset, an offset without
a quotation or a missing comparison prevents publication of the whole result.
Earlier results stay in history.

For potentially supporting quotations, **View source review** links to a
current [source independence review](analysis.md#check-source-independence)
when an investigator accepted a direct dependency between the selected
versions of the claim and support, or between two supporting sources.
A reviewed passage match must overlap both quotations. The warning reflects
current decisions and leaves the saved suggestion unchanged.

### Compare passages

In a saved **Compare a claim** result, open **Compare passages**. Each
highlight includes up to 110 characters on either side. For an extraction,
the context stays inside the cited segment. Follow a heading to the finding,
then open the cited message, call transcript, extraction or original. This
view reads the saved result locally. Starting a new comparison still uses
the configured model route.

If case evidence changes while a claim or reply comparison is opening,
Pandect withholds the page. Reopen the comparison to check the current
sources. This can also happen during an unrelated import in the same case.

Check the source count before reading the sequence. A copy or an unresolved
result can lack a verified quotation. Pandect orders quotations only when
each has a recorded message or call time. Equal first times share the earliest
label. A date alone or an unknown time keeps the original comparison order.
Collection time describes acquisition. Even the earliest selected account
can repeat an earlier publication.

**Same wording as the claim** means that the two cited strings are identical.
A denial can repeat a claim. Check the speaker or author separately from the
subject. An exported sender can be relaying another person's words.
Use [source review](analysis.md#check-source-independence) to record evidence
for or against shared material. For a contradiction, another reading or no
useful interpretation, open the finding, [mark it Important](cases.md#important-items)
and record a dated note. Leave uncertain authorship, intent and tone open.

#### Disputed crossing exercise

The [synthetic exercise](../text/tests/test_claim_comparison.py) uses one
report about a cancelled midnight crossing and ten comparison records.
It runs the default eight-word overlap check and checks the quoted ranges
against the supplied text. The decisions in the test are scripted.

| Account | Observation |
| --- | --- |
| Reprint and syndication | Both repeat the sentence. Counting them as independent needs a source review. |
| Denial and correction | The same sentence appears between words that dispute it. |
| Question and mixed reaction | Both repeat the claim. One asks whether it is true. Praise of one person and criticism of another leave the claim unresolved. |
| Paraphrase and routine announcement | Neither reaches the overlap threshold. A different description can still address the same crossing. |
| Different language and unrelated notice | No passage is proposed. The comparison leaves both open. |

Six matches span all three proposed decisions. Reading the surroundings
exposes the denial and correction that the matching words alone miss.
This checks display and citation fidelity. It provides no measurement of
model accuracy or investigator agreement. Subject-specific tone and translation
need separate evaluation.

## Pairwise authorship comparison

In **Case overview → Analyze evidence → Compare two writing samples**, assign
original texts or messages to two separate samples. Choose **First writing
sample**, **Second writing sample** or **Leave out** beside each source. These
choices follow you through source pages and searches. The saved report gives
both directions of predictive compression, character and linguistic measures,
and highlighted examples of similar and different usage. Inspect each document
pair, its vocabulary coverage and the effect of omitting a copy-linked group. See the
[pairwise comparison guide](pair-authorship.md) for exclusions, probability
requirements, local training, the example run and held-out benchmark.

## Descriptive writing profiles

**Describe writing style** (`style_profiles`) uses original text records and
messages. It excludes formatting introduced by OCR, transcription or
translation. It counts punctuation, capitals, vocabulary, function words,
spelling variants, message/sentence lengths, abbreviations, Unicode symbols,
three-word phrases, greetings and sign-offs, with exact spans. Symbol counts use
code points, not full emoji sequences, and include non-emoji. Spelling variants
are observations, not error diagnoses.

Preparation parameters retain:

- `exclusions`: source IDs mapped to `[start, end]` character spans.
- `exclude_quotes`: default true for quoted lines and paired straight/curly double
  quotes; these remain disclosed candidates.
- `contexts`: source language, `origin`, channel, topic, audience and attribution.
  Non-`original` origins exclude writer-formatting measurements.

Language is supplied, never automatically identified or split at code switches.
Mixed/unknown labels remain visible; attribution can describe shared accounts.
Topic, genre, channel, audience, autocorrect, dictation, editing, translation,
OCR and transcription can change features without changing writer.

Each sample needs at least 30 usable words, including 12 distinct words, after
exclusions. A comparison applies these minimums to each group separately. The
vocabulary ratio measures distinct words divided by total usable words. It can
fall as a sample grows and has no minimum. Samples below either word-count
minimum retain their counts with **insufficient evidence**. Profiles infer no
identity, personality, protected traits, truthfulness, intent or mental state; see
[style/topic/genre research](https://aclanthology.org/C18-1238/).

Writing runs saved under method version 2 used a 10% minimum vocabulary ratio.
To apply the current rule to the same selection, open the saved run and choose
**Start another run with these inputs** under **Run again**.

Word counts and their cited examples use the same case-folded tokens. A
contraction such as “it’s” counts as one token and a spelling such as “Straße”
can appear under “strasse” while its citation preserves the original wording.
Capitalization examples cite uppercase letters. Punctuation and symbol examples
cite the exact characters counted by those features.
Repeated three-word phrases cite exact passages across punctuation within
usable text. Examples never cross an excluded span.

Open a saved **Describe writing style** report to read **How the sample reads**.
Its description uses the saved measurements and observed forms. The examples
in **Wording in context** show how recurring phrases appeared in the originals.
Each phrase count covers occurrences in the usable sample. A single message
can contain several occurrences. The highlighted passage preserves the
original spelling and punctuation at a saved citation. Open its source to
read the surrounding exchange. For a direct message, **Search this
conversation** looks for the literal phrase across both participants in the
current transcript. This search can return different matches from the saved
profile, which groups words across punctuation.

**All phrase counts** includes saved terms with no cited example. **Writing
patterns** shows the available length and punctuation measurements and
examples of frequently counted forms. **All result entries** opens the full
retained report. Older reports can have counts without a usable citation. The
reader keeps the original counts, eligibility decision and method version.
On a person's report, owners and editors can choose **Compare writing over
time** to select two periods from the currently available messages.

**Compare writing over time** (`style_change`) compares two source lists
(`group_a` and `group_b`) that cannot overlap. It reuses prepared text, counts
and exclusions, and reports coverage. Examples show where features support,
contradict or overlap the group patterns. A lack of contrary examples cannot
establish that one person wrote everything. Three-word phrases keep their
counts and exact spans without crossing excluded text.

Insufficient samples yield no conclusion. Sample size, period, recipient,
channel, language and topic can affect the comparison. This method neither
ranks authors nor determines whether the writer changed.

Groups disclose channel context and present/missing reported message times;
upload/collection times never become writing times. An observed-style interval
requires adequate groups, timed usable samples, disjoint periods and differing
features. It spans the last earlier-period message to first later-period message,
without locating an actual change, filling gaps or establishing a new writer.
Unknown/overlapping periods produce no interval.

### Choosing a writing comparison

| Question | Tool | What the case retains |
| --- | --- | --- |
| How does a passage compare with recent messages from selected senders? | [Quick comparison](#compare-a-pasted-writing-sample) | No saved sample or report. |
| Which of two people writes more like a disputed sequence? | [Compare two writers](#compare-two-writers) | No saved comparison or change to recorded senders. |
| How do two groups of originals compare? | [Compare two writing samples](pair-authorship.md) | A local report with measurements and cited examples. |
| Whose writing in this case most resembles a sample? | [Find similar writers](#find-similar-writers) | A report with its source inventory and any pasted sample. |

These comparisons run locally. The optional installation-wide
[request audit](request-activity.md#headers-search-terms-and-bodies) can
retain submitted text even when a tool saves no case report.

### Writing samples by person

Open **People** in the case navigation, select a person, and choose **Writing style**.
Current case members can read saved runs and their available sources. Owners
and editors can queue **Describe writing style** or **Compare writing over time**.
Both methods run locally without AI credentials.

The sample includes active direct and group messages from across the case with
the selected person recorded as sender. A sender attribution can represent a
shared account. Results describe the selected writing and cite its sources.
They cannot verify who wrote a message.

Date filters use the reported message time and include both boundary dates in
your display timezone. A profile without date filters also includes undated
messages and imports that supply only a calendar date. Date-only messages
cannot establish a writing time or interval boundary. A comparison requires
separate earlier and later periods, each with a start and end date.
The form shows the matching count before submission and indicates when the
count is being refreshed or unavailable. A run supports up to 10,000
messages and 16 MiB of message text. Narrow the dates when a selection exceeds
either limit. Within those limits, the run retains the exact ordered originals
and their checksums. Processing shows progress, and retries keep the same
originals and periods. If an original is archived or access is removed before
publication, the run stops without publishing a result.

The worker reads messages in bounded batches and calculates measurements across
each entire period. A message whose automatic quotation candidates exceed 200
is excluded in full with a recorded reason. Results show the examined and
usable counts, selection dates and timezone, and a selection of cited examples.
Displayed examples and terms are limited for readability. The result's selected
messages list is paginated. Readers reuse byte verification while the case's
evidence revision stays the same. The download retains full provenance. Each
included message links to the analysis from its
evidence history, even when the report does not use the message as an example.

### Compare a pasted writing sample

From a person’s **Writing style** page or a saved profile, choose
**Quick comparison**. This saves no report or sample to the case. Owners and editors can paste a passage and compare
it with active messages attributed to senders in the same case. The person
whose report you opened stays in view. Each comparison runs locally for that
request. It requires no saved profiles, external service or new evidence record.

Paste up to 8,000 characters with at least 30 usable words and 12 distinct words.
By default, cases with up to 12 senders compare all of them. In larger cases
choose 2–12 senders. Each can supply up to 72 recently added original messages
across all dates. The reader skips messages longer than 2,048 characters and
limits each reference to 24,000 characters. Opening the tool from a dated
report selects the person and starts a fresh reference. Original-message links
show what was included and which examined messages were excluded for quotes
or overlapping wording.

The result orders eligible senders by the average gap between their measured
writing habits and the pasted sample. Open **Compare measurements** to see
the values side by side, or **Reference messages examined** to inspect the
originals. A gap is measured in percentage points. Two people can use the same
capitalization and punctuation patterns, and the writer may be absent from the
comparison.

The **Held-out sender agreement** check compares passages from one conversation
against writing from other conversations. It selects whole messages within
75–150% of the pasted word count, with a minimum of 30 usable words and 12
distinct words. A result of 4 out of 5 means five
test passages clearly favored that person and four carried their sender label.
The detail for each sender also shows how often passages attributed to them
correctly picked them. A supported lead requires at least three testable
conversations per eligible sender, a lead of at least one percentage point,
and at least 75% agreement for both checks on the leading sender. Its distance
must also be within the range of that sender's correct matches. A separated
closest style may still be shown when these checks are inconclusive. The method
cannot supply an authorship probability for the paste. Shared accounts, quotations
and a change in language, audience or genre can affect the result.
[Evaluation across short texts and different types of writing](https://downloads.webis.de/pan/publications/papers/stamatatos_2022.pdf).

### Compare two writers

From **People** or a person’s **Writing style** page, choose **Compare two
writers**. Use this when you believe one of two named people wrote a whole
sequence of messages. Case owners and editors can run the comparison locally.
It creates no evidence, saved analysis or change to a message’s recorded sender.

1. Choose both people. Paste the disputed messages in order, one message per
   line, or mark original case messages as **Disputed message**. For a paste
   from a known conversation, select an original message from that conversation
   to identify the origin. Selected case messages supply their own context.
2. In **Choose case messages**, assign examples you can confirm to the first or
   second writer. Search or page through originals as needed. You can assign
   an example to a different person from the recorded sender. Confirm that you
   know who wrote the examples and that they are outside the disputed exchange.
   A paste has no reported time for Pandect to check. Choose **Compare sequence**.
3. Read one result for the whole sequence. **Favors [writer] in this
   conversation** means comparable tests from both writers supported the lead.
   Read each writer’s count to see how often their confirmed test sequences
   favored that person as strongly as the disputed sequence did.
   **Closer to [writer] · confidence undetermined** means there was a clear
   style difference but insufficient validation in that context. **Inconclusive**
   gives the reason, such as a near tie, too little writing or a poor fit.

The method verifies the selected originals and compares the same six writing
habits as the pasted-sample tool. It supports up to 72 messages per role, 8,000
disputed characters in total, and 24,000 reference characters per writer with
at most 2,048 in each reference. The sequence and each profile need 30 usable
words and 12 distinct words after exclusions. Quotations, copied wording and
references overlapping a dated disputed period can reduce coverage.

The confidence check uses confirmed sequences from the disputed conversation.
Each trial matches the usable message count and contains 75–150% of the
disputed word count. A gap of at least 12 hours between confirmed examples
starts a new test period. When possible, the writer’s profile comes from other
conversations. Otherwise, the earliest third of periods (at least one) is
reserved for profile building before later periods are tested.

Version 1 requires a one-percentage-point lead and a fit within the closer
writer’s observed variation, allowing one point of tolerance. Both writers
need at least three comparable test periods and at least 75% correct outcomes
each. A lead as strong as the disputed one must occur more often as a share of
the favored writer’s tests than of the other writer’s. These are decision
rules. Several periods in one conversation still represent one context. If a
writer has confirmed examples only in another conversation, confidence is
undetermined. Actual counts and original links let investigators inspect what
the result rests on. The tool provides no calibrated authorship probability.

### Find similar writers

Choose **Find similar writers** from People to compare one unknown writer with
the rest of the case. Paste a passage, select original messages, or choose
attributed passages. A direct conversation and the **Writing style** page
also open a picker for a particular contact. Choose their whole side, select
messages, or enter a count to preview evenly spaced originals. Review and
adjust the selection before choosing **Find similar writers and save report**.
Pandect reads the bounded candidate inventory before locking the case for
submission. It checks current edit access and the evidence and people revisions
under lock. A changed inventory requires a fresh review. Scoring runs in the
background on the saved selection.

A report retains the exact pasted text as a private analysis input. Pandect
explains this before submission. Authorized case members can reopen it in the
report and its download. Identify the source message or passage when known
so Pandect can exclude that conversation or document from the references.

#### Reference writing

Pandect uses the eligible writing of every included case person. Recorded
message senders and unambiguous recorded plain-text email senders qualify for
style comparison. Use **Attribute writing** to assign the writer of a
passage in a letter, note, email, or other retained written source. Assign
different spans when a source contains more than one writer. Author
assignments preserve the source and exact passage bounds and distinguish
recorded attribution from confirmed authorship. Choose **Selected passage**
and copy the exact words, or explicitly choose **Entire source**. Use **Change
attribution** on the existing span to replace the writer or confirmation.
Confirm authorship again if you verified the replacement.
If another investigator changed it, review the latest attribution first.
**Back to writing sources** keeps the document, search and page. A mixed or ambiguous source
needs an attribution decision before its affected words can enter a profile.

The search excludes both sides of each identified disputed conversation, the
disputed written source, quotations, forwarded wording, and matching copies.
When studying a group, a reference from another group must have a distinct
thread ID. A disputed group without a thread ID rules out all group references.
Saved reports and downloads recheck that file originals remain available even
when Pandect can reuse an earlier check of the writing inventory.
Image-only messages and screenshot transcriptions provide no original
message writing. A readable, attributed written passage can have its own
retained source. Owners and editors can rule people out for an individual
search. A report records those exclusions and the versioned original
inventory, and processing checks the current case and retained sources.

#### Reading the result

The report compares six writing habits, four-character patterns, and the
same character patterns after masking topic words. Each uses the same
contributing originals. The character methods mask recorded name components
from the saved case roster as well as numbers, email addresses, and links.
The search groups exact copies, equivalent word sequences and passages linked
by an uninterrupted sequence of eight words. A chain of matching passages
counts as one group. It retains the first usable original in inventory order.
A shared template or a common phrase can link independently written messages.
Reference groups that overlap the sample or span multiple attributed writers
are excluded entirely. The saved inventory includes their originals and the
download records the group memberships. **Excluded text** lists each marked
range and its reason in the saved sample or source inventory. Each contributing
passage carries up to 30 words of weight within its context. Each context also
carries up to 30 words of weight. The displayed word counts still describe the
actual text.

Inspect each similarity score and rank beside the combined ranking. The
combined rank gives each method equal weight and averages their ranks. A
lower average rank means a closer measured style. The summary names a
**Closest measured style** only when all three methods put the same person
uniquely first and that person still leads when the weights change. A tie,
disagreement, or change of leader produces **Too close to call**. The table
remains available for inspection. A single rankable candidate cannot win
the comparison. Authorship remains **Inconclusive** for a rankable sample.
A calibrated authorship estimate or a conclusion that no case writer fits
requires independent validation on comparable writing.

Read the sample and its original links, review the visible exclusions, and
inspect coverage by source type and attribution. A sample and a ranked
profile each need 30 usable words and 12 distinct words. People with sparse
writing remain visible. Earlier reports retain their original scores. On a
saved full-history report with writing-habit scores, owners and editors can
choose **Compare all three methods** to queue a linked report with the same
sample, exclusions, and reference inventory.
On a three-method report made before the group checks, **Reanalyze with copy
checks** runs the current method on the same inventory.
On a version 3 report, **Recheck method agreement** queues the current rule.
Earlier reports retain their saved measurements and decision explanations.

In **Inspect comparison**, each score gap is the writer's score minus the
strongest other writer's score for that method. Positive gaps indicate a
lead on that scale. For a unique combined first place, Pandect also omits one
reference conversation or written context at a time, up to eight evenly
spaced contexts. The questioned writing, other writers and copy groups stay
fixed. Each omission links an original from the omitted context and reports
whether all three methods still put this writer first, another writer drew
level or ahead, or the remaining writing was insufficient. These checks
describe how much a result depends on the available references.

Under **Inspect comparison** for any ranked writer, **Compare original
passages** queues a local pairwise comparison. It uses up to eight
contributing originals per side, each at most 6,000 characters. It spreads
the selection across available contexts and the frozen source order. It chooses
at most one attributed passage per retained original, independently of the
scores. Longer passages still contribute to the full
ranking. The comparison shows how many originals qualified, the measured
habits and contradictory observations, citations, frozen character-vocabulary
coverage, directional PPM scores, and the effect of omitting each source
group. Use **Back to writer ranking** to return to that candidate. Viewers
can reopen saved comparisons. Cited offsets refer to the analyzed passage.
Links open highlighted original text, the retained extraction, or the exact
pasted sample. See [pairwise authorship verification](pair-authorship.md).

The candidate list can omit the actual writer. The pair measurements explain
only the selected comparison and do not update the ranking. Recorded senders
alone cannot establish how distinctive a habit is in an independently
verified writer population. The case search returns a null same-author
probability. The [writer-search benchmark](conversation-writer-ranking-benchmark.md)
reports correct leads retained and false leads with and without the
sending participant. It also compares background scores from other writers,
PPM, and expanded linguistic features at the same development false-lead
budget on SMS and controlled chat. In the
[supervised classroom study](confirmed-writers-study.md), every unanimous
lead pointed to the wrong writer even with the actual writer present.

Owners and editors queue one local job for the whole sample. The report
accounts for all eligible reference originals without sampling a fixed number
per writer. The case inventory, sample, and individual sources are subject to
configured byte limits. The questioned sample supports up to 10,000 selected
originals or 65,536 pasted characters. Material above capacity produces an
error with its reason. Reports and downloads recheck case access and
retained source availability. Find saved reports in **Processing** or on the
contact’s **Writing style** page.

### Two-writer validation pilot

Run the local pilot with wholly verified examples for two people from one
case. An active, verified case owner or editor is required. Keep the JSON
manifest and results in private storage outside the repository. The manifest
has a `writers` list of two objects, each with a `person_id` and a list of
confirmed `message_ids`. Use distinct people and message UUIDs. Each writer
can supply 1–500 messages, up to 2,048 characters each and 256,000 characters
in total per writer. The manifest is limited to 128,000 bytes.

```sh
uv run --locked --env-file .env python manage.py run_authorship_pilot --case CASE_UUID --actor ACTOR_UUID \
  --manifest /path/to/private-manifest.json --counts 2 5 10 25 50 all
```

The command compares the existing writing habits with masked character
four-grams using cosine similarity. It evaluates both methods on the same
held-out writing. It reserves complete conversations where there are several,
and earlier periods for reference and later periods for testing when there is
one. It reports these two contexts separately. **All** uses the usable
messages in a held-out set within the supplied manifest. With the real writer
withheld, only one writer remains, so the pilot checks whether that other
profile fits on its own. It reports that separately from runner-up comparisons.
The output includes counts and coverage and omits message text. This two-writer
pilot measures performance on the confirmed examples and does not establish a
case-wide probability or a minimum that applies to other cases.

## Daily conversation analysis

[Daily breakdown](evidence.md#daily-breakdown) analyzes the active transcript
for a reported pair one calendar date at a time. The case reporting timezone
and the source date of date-only messages determine membership. Imported
copies count the same way as in **Messages**. A report retains the source
selection, processing version, and citations. Reports are AI suggestions about
topics, reported outcomes, and tone expressed in the day's messages.

When the owner enables automatic daily reports, eligible days use the configured
message-session summary route if external services are available. Pandect checks the day against
`PANDECT_ANALYSIS_MAX_SOURCES`, the method ceiling of 500 messages, and a total
of 64,000 characters. Long days are processed in bounded requests. When the text or
configured limits prevent full analysis, the tab shows insufficient coverage
and still shows counts.

## Conversation sessions and interaction

Cited model methods allow up to 100 suggestions, 1–10 citations per suggestion,
and 4,000 characters per suggestion or quotation. Suggestions and quotations
must contain non-whitespace text. Quotations must copy contiguous selected text
exactly. Repeated wording, including overlapping occurrences, needs an exact
start offset. Topic and claim analysis can correct the
offset of a unique quote and retain a partial result when other suggestions
fail validation. If all are rejected, claims fail and topics can retain
independent keywords. Links and session summaries fail on any invalid citation.
Cross-channel links allow up to 64,000 characters. Check negation, sarcasm,
hearsay, relative dates and missing exchanges in the cited sources.
[Worker diagnostics](background-tasks.md#failure-inspection-and-recovery)
record the rejection category without payloads.

The [conversation reader](evidence.md#reading-conversations) groups active
messages for the reported pair in a local background job. It carries the open
session across processing pages, even for exchanges with more than 500 messages
or one million characters. Opening the reader uses saved results. **Group this
conversation** queues a fresh revision. Distinct earlier groupings remain
available. An identical membership appears once.

A requested summary of a saved session uses its exact ordered originals. Long
sessions receive a series of reports, each covering up to 16,000 characters
within the configured source limit. **View summary coverage** shows
the message numbers covered by each report and the status of other ranges.
An archived message, a message containing only whitespace, or a single message
over 16,000 characters leaves a gap.
Other eligible ranges can finish. **Request summary** can fill missing ranges
using the [case’s selected AI backend](cases.md#external-ai-and-hosted-search). A summary of an
earlier fragment remains attached to its original membership. The reader loads
summary coverage for the visible sessions together, including reports saved
against earlier revisions with the same ordered originals.

**Read inferred message sessions**, **Inspect message timing** and **Summarize
message sessions** accept direct text messages. Include each message with
inferred grouping, start a session there, or explicitly continue the previous
session. **Leave out** excludes the message from the analysis.
Select exact call transcripts/transcriptions under **Inspect keywords and topics**
or **Suggest claims and commitments**; cross-channel comparison also accepts calls.

`sessions` orders reported times, breaking ties by message/source IDs. Untimed
messages, including imports that supply only a calendar date, form unresolved
singletons and never bridge exchanges. Session time ranges exclude date-only
messages and include explicit midnight. If a run was still queued under an earlier
method version, start it again to use the updated clock rules. Source-native
participant context stays scoped to its export; otherwise same-case reported
pairs define streams without verifying identity. Forms default to 60-minute gaps,
range 1–10,080; omitted/cleared `gap_minutes` uses the processor's 120 minutes.
A greeting after a farewell can start a session after five observed minutes.
When a gap would otherwise start a session, a reply can continue the open
session for up to four hours. The export must uniquely identify an earlier
message in the same stream and export, and the target must be within those
four hours. Without a supplied reply reference, the other participant’s next
message can continue a clear English question with a matching yes/no, time or
place answer. This wording check examines complete messages up to 8,192
characters. A supplied ambiguous or conflicting reference rules out this
wording inference. **Grouping details** records the reason, the elapsed time,
and the two originals. These are inferred continuations.

Readers retain messages/order, boundary reasons, participant associations,
supplied native message/thread/reply references and first/last times. Inferred
session numbers are independent of native threads. `break_before`/`join_before`
adjust selected source IDs in new run versions. Missing exchanges/simultaneous
topics can cause incorrect boundaries.

`comm_patterns` measures counts, UTC hours, turn changes, apparent initiations,
spans and response intervals using those exact groups/cues/adjustments. Each
session's order, reasons and measurements remain inspectable. Intervals measure
consecutive different-sender selected messages within a participant/time group,
not verified replies, reading, deliberate nonresponse, relationship quality,
motive or emotion. Self-addressing shows no other participant's response.
`compare_split_at` requires an explicitly zoned ISO timestamp; groups show
denominators/coverage. Mid-session periods retain fragments, not new initiations.
Untimed spans/export gaps remain unknown.

**Compare exchanges across channels** (`conversation_link`) uses participants
and timing to pair adjacent messages, phone calls and FaceTime calls. The form
accepts 0–1,440 minutes and starts at 10 (`time_window_minutes`). Zero compares
equal times only. Internal callers can set `window_minutes` to 0–10,080.
When neither parameter is present, the method uses 180 minutes. The run keeps
wording overlap as a separate weak cue. Optional `semantic_links` uses two-sided model
quotations for specific references, reported events, corrections, and
question/answer pairs. Standalone reference and event links require the same
quoted target in substantive citations from different originals with different
content. A short yes/no is eligible alongside a substantive cited question.
Corrections publish through claims analysis and remain context in exchange
comparisons. One-sided citations remain
unresolved/partial. Broad topics and ambiguous references remain available in
the report. Temporal output caps at 250 candidates, with omissions and partial
coverage disclosed.

`session_summaries` sends selected messages through shared content processing in
inferred-session chunks, up to 16,000 characters/chunk and 20 chunks/run. Each
summary discloses its chunk and selection in the saved run. Oversized or missing
chunks limit coverage. This adapts [iMessageLLM](https://github.com/aaronspindler/iMessageLLM)
without two-person reduction or inference-boundary bypass.

## Message CSV imports

Pandect imports direct and group conversations from the iMessage and WhatsApp
CSV profiles below. See [Message HTML imports](#message-html-imports) for
iMessage HTML and [Instagram message imports](#instagram-message-imports) for
Instagram JSON exports.

Choose **Import message CSV** from **Conversations → Import messages**,
Add evidence, or a retained document's **More** menu. **Cancel** on the
upload form returns to that entry point. The review and results keep the
Conversations list page or the Add evidence selection and filters.

Upload or select one active CSV and confirm its export timezone. The retained
CSV and HTML pickers list up to 25 matching documents per page, plus the
selected export. **Find a retained export** filters by title, filename or
source. **Include other file extensions** finds atypically named files.
The original filename, source when supplied, date added and short record ID
help distinguish similar titles. Type a city to
narrow the timezone suggestions. Before publishing, compare the sample
timestamps with their display times and offsets. Dates alone have no converted
time. To continue with a CSV archived during review, restore it first. You
can also select a new CSV.
**Limit by date** accepts either or both boundaries, inclusive of the complete
day in the export timezone. Leave both blank to review all dates. Pandect
detects the format from the exact headers in any order.

**iMessage (18 columns)** uses `Chat Session`, `Message ID`, `Message Date`,
`Delivered Date`, `Read Date`, `Edited Date`, `Deleted Date`, `Service`, `Type`,
`Sender ID`, `Sender Name`, `Status`, `Replying to`, `Subject`, `Text`, `Reactions`,
`Attachment`, and `Attachment type`.

**WhatsApp (15 columns)** uses `Chat Session`, `Message ID`, `Message Date`,
`Sent Date`, `Type`, `Sender ID`, `Sender Name`, `Status`, `Forwarded`,
`Replying to`, `Text`, `Reactions`, `Attachment`, `Attachment type`, and
`Attachment info`.

Both support UTF-8 with an optional BOM, quoted commas and multiline text.
For supplied quotes and earlier wording, see [reply excerpts](#compare-a-reply-excerpt).
Message CSV and HTML imports allow 250,000 source rows and 50,000 ready rows per
review, with up to 64 MiB of ready message text and 25,000 ready attachment
references. The worker also limits the expanded publication staging stream to
192 MiB. Export a shorter span if the source exceeds its row limit, or select a
shorter date range if the ready rows exceed a review limit. Unpublished work
leaves the retained source available. Message CSV files allow 100 MiB. Fields
allow 131,072 characters and each message allows up to 1 MiB UTF-8. Preparation,
review and publication stream rows in bounded batches.

Background preparation creates no people/messages. Review shows contact labels,
counts, times, text and excluded-row reasons. In each participant's **Person**
chooser, pick a case person or choose **Create a person** and enter their
details. Names/numbers are unverified
suggestions, never automatic matches or split names. New person records can use a
name, phone number or email; selecting an existing person needs no account phone number.

Confirm that the file contains one conversation. Pandect rejects files with
multiple distinct chat labels. It detects a group when it finds at least two
distinct, nonblank incoming Sender IDs anywhere in the file, including outside a
selected date range. For a direct conversation, outgoing messages go from the
account to the other person, and incoming messages reverse that direction. For a
group, choose one case person per incoming Sender ID with ready messages and
choose the export account if there are ready outgoing messages. Each ready group
row records its confirmed sender and the retained CSV as its group destination.
Review excludes incoming group rows with a blank Sender ID and shows the reason.
If more than 100 incoming senders have ready messages, review a shorter date range.

Changing the timezone or dates requires a fresh review, which can use the same
retained CSV. Missing times stay unknown in unrestricted imports. A date-limited
import excludes messages
without a usable date and counts messages outside the range separately.
Malformed, ambiguous, or nonexistent local times, attachment-only rows,
WhatsApp system notifications, and unsupported directions are excluded.
The full CSV remains available for source review.
Confirmation publishes only ready messages from the reviewed selection.

**Review excluded rows** and **Review all message rows** show 25 matching rows
per page. Review and confirmation share a budget of 10 requests per minute per
user and 30 per case. Excess requests return HTTP 429 before source reads or
queueing. Summary and progress pages remain available.

Confirmation queues a separate publication run. New confirmations reserve
ready rows against daily UTC limits of 100,000 per account, 150,000 per case,
and 500,000 per installation. Retrying the same confirmation reuses its
reservation. Review and publication use the same row interpreter. When local
storage supplies a source identity, the worker stages verified rows before
taking the publication lock and checks the identity again under that lock.
Publication verifies current edit access, source integrity and the reviewed
interpretation before atomically saving people,
messages, source links and results. Reruns reuse rows already published from the
same CSV. A new direct-message export links an active case message when an active
export and the new file each verify the native ID occurs once across all rows.
Their format, service, exact text, confirmed sender and recipient, and recorded
time must also match unambiguously. A missing timestamp, date alone, missing
ID, repeated ID within an export, or multiple matching records keeps the row
separate. Use the same case people and the correct export timezone when preparing
an overlapping file. Both original CSVs and their individual row metadata remain
available. Group messages retain their individual export as the destination.

Local file checkpoints can speed review. Earlier previews or storage without
verified checkpoints use whole-file verification. Changing eligibility or
interpretation requires fresh review. Earlier serialized previews also need a
new review from the retained CSV.

The completed import shows how many messages were added, linked to this export,
already retained from this CSV, or excluded. **View conversation** opens a
published or reused direct message within the reviewed selection. For groups,
**View retained message** opens an individual
message and **Retained messages** lists the confirmed selection, including reused
records. Direct messages from both services can appear together for the same
confirmed case-person pair.

Decoded **Text** is preserved untrimmed with source row/exact character range;
CSV bytes stay exact. **Message ID**/**Replying to** retain native references;
**Chat Session** stays a label, not a native thread ID. **Info → Imported source
context** lets you open each retained export row and inspect its service,
direction, contact claims, reactions, attachment references, and other supplied
fields. WhatsApp's `Sent Date`, `Forwarded`,
and `Attachment info` stay in this metadata. `Message Date` determines the
message time. Reactions create no messages, markers recover no history, and
attachments are never opened or fetched.

Publication queues checks for newly created messages using the current
case settings and configured routes. **Follow message analysis** shows progress, including
insufficient inputs and stopped work. **Analysis details** opens individual
checks and preparation. **Run import analysis again** starts a new batch under
current settings. [Automatic message leads](#automatic-message-leads) also scan
eligible historical messages. Other import checks retain their existing history.

Applicable checks include identifiers, dates, keywords, reported writing
profiles, repeated wording, and model-generated topics and claims when enabled. Sessions,
pair timing, summaries and cross-channel exchange comparisons require direct
messages. Writing comparisons split timed samples by reported sender without
dividing equal timestamps. Insufficient samples produce counts and coverage.

Preparation processes up to 25 new messages per step, with unknown times last.
Individual checks keep their own input limits and can include bounded active
case history for matching participants or native threads. Session checks can
include neighboring messages that qualify for the four-hour continuation rule.
Saved results disclose the actual scope. The separate local grouping job
follows the complete active pair across pages.

Preparation and execution verify current edit access and service settings. Retrying a
failed preparation resumes without duplicating checks. Confirm the interrupted
worker stopped before using recovery. See
[Processing recovery](analysis.md#retained-processing).

### Compare a reply excerpt

Both supported CSV profiles also accept a **Quoted text** column and,
with it, an optional **Previous text** column. Use these only when present in
the supplied transcript. Preserve the export as received. Never copy a parent
into an empty quote field. A file inventory supplies no message text.

- **Replying to** identifies a parent by **Message ID** within that export.
  **Quoted text** holds the literal excerpt on the reply row. The reply's
  **Text** remains separate. This follows the distinction in
  [IPED's reply representation](https://github.com/sepinf-inc/IPED/blob/1d3117ec2219effa8beffc9690328bf98046854b/iped-parsers/iped-parsers-impl/src/main/java/iped/parsers/telegram/Message.java#L401-L420).
- **Previous text** holds one supplied earlier version on the parent row.
  An **Edited Date** by itself supplies no earlier wording. The standard
  profiles continue to work with their original columns.

Open the reply's **Info → Imported source context**. Choose the relevant
export and select **Compare reply excerpt**. The comparison reads the
selected CSV and rechecks its SHA-256, the two export rows and the message
originals. Interactive checks accept up to 16 MiB with a two-second read
budget. Opening an excerpt counts toward the message row review limits
of ten requests per user and thirty per case each minute. Larger exports
remain available in Evidence.

A full match covers the entire field. A partial quotation marks a unique
literal substring in context. Spacing, case, punctuation and line breaks
matter. If a phrase repeats, the comparison leaves the passage unselected.
Different wording can match an earlier version. No outcome establishes
intent. Missing or unavailable parents remain open. Duplicate IDs in one
export stay ambiguous, including duplicates outside the import selection.
An ID in another export cannot supply a missing parent.

**Source positions and checksums** identifies both rows and the original
export. Character offsets start at zero and exclude the end. Row offsets
refer to decoded CSV text without the UTF-8 byte-order mark. Quotation
offsets refer to each decoded field after CSV unescaping.

## Message HTML imports

Choose **Import message HTML** in **Conversations → Import messages** or
Add evidence. Keep the export’s attachments folder intact for review. Select up to
64 conversation HTML files from the same export, confirm the export timezone,
and optionally limit the review by date. The importer recognizes the iMessage
conversation structure with sent/received message containers and timestamp links.
It retains the original HTML, message text and whitespace, IDs, source positions,
and ordered parts. Nested copies of chronological replies do not add another
message. Source notifications and unsupported rows appear in the review with
their exclusion reasons.

Once preparation finishes, choose the export's **Attachments folder** and select
**Match and upload attachments**. Keep the export's original subfolders. The
browser matches full relative paths across the prepared conversations and sends
referenced files one at a time. A folder of 10 GB or more can include material
from conversations you did not select.
Unreferenced files stay on your device. Shared-link artwork is never fetched.
If a transfer stops or times out, retry the folder to continue with files
still needed. A late reply cannot start another upload. A
single conversation also offers individual file pickers that work without
JavaScript. Open each conversation's review to confirm its participants and
publish its messages and supplied attachments. From an individual review,
**Back to HTML conversations** reopens the batch. The batch keeps your return
to Conversations or Add evidence.

Unpublished files stay private to their review and expire 24 hours after it
starts. To supply files later, prepare another review from the retained HTML.
Reuploading the same HTML with the same filename, title and source under the
same case and uploader also reuses the active original. Each HTML file can be
up to 100 MiB and each attachment up to 1 GiB. A review can stage up to 16 GiB,
subject to shared staging space and the case's
[retained evidence limits](evidence.md#creating-and-editing-records).
If several reviews reference the same file, each review stages its own copy.
HTML attachments and Instagram uploads share the same account, case and
installation staging limits. Each copy counts toward those limits.

Open the conversation to see its linked attachments. Photos and stickers are
image evidence, audio is audio evidence, and video is available as a downloadable
document original. Find retained images in **Images**. A supported
attachment can be a message's entire content. Missing attachments appear in the
import report, including filenames when recorded. Messages containing only missing
attachments have no transcript entry. Messages with a caption or another available
attachment retain that content. See [Original previews](original-previews.md) for
supported preview and playback formats.

An HTML export and an iMazing CSV can link to one active direct message in
either import order. The native ID must be unique in each source. UUID casing
is ignored for matching, and each source keeps its original spelling. The
confirmed case participants, direction and exact nonempty text must agree. A service
omitted in one export is unknown; conflicting recorded services prevent a
match. Incoming times may differ by up to two seconds after timezone
interpretation. Outgoing times must agree. Both source observations remain
available under **Info → Imported source context**. The transcript keeps the
first retained time. When the displayed source differs, the message details
show its time alongside the transcript time. Repeated IDs and ambiguous
candidates remain separate.
The two-second allowance applies only across HTML and iMazing CSV.

## Instagram message imports

Owners and editors can choose **Import Instagram messages** in **Conversations
→ Import messages** or Add evidence. Choose the extracted export or one
conversation folder, then choose the conversations to review. Check **Full path**
when folder names are similar. Keep the original folder structure. Pandect
recognizes numbered `message_N.json` pages with Instagram thread metadata and
uploads only selected pages and their referenced photos and videos. Without
JavaScript, choose **Review files individually**, stage the numbered pages of one
conversation, and supply each attachment using its displayed path. Pandect
checks that each selected file has the exact filename shown in the path.
Check the folder yourself when several files share a name.

Check the message count and missing attachments at the top of the review.
Associate reported names with people in the case. The review identifies
page numbering gaps, unresolved senders, and unavailable or
unsupported attachments. A gap describes the selected pages. Check the original
export when judging coverage. The result reports what was published and omitted.
An unresolved message remains in the JSON source. A message with available media
can be published without text. Missing timestamps remain unknown.

JSON and media stay in private staging until you confirm. The review and its
completion result belong to the case and the account that started it.
Return to **Import Instagram messages → Your open reviews** or **Processing**
to find your drafts, queued publications and failed attempts. Resume an
interrupted draft before its expiry, or choose **Cancel review** and confirm.
If preparation times out, retry the selection. Pandect checks which files
arrived before resuming the upload.
Open a failed attempt and choose **Retry import** while the files are available.
**Completed imports** lists links to the conversations in reverse start order. Canceling an unconfirmed review or
letting it expire after 24 hours clears the staged files. Start a fresh review
and upload the files again. Each account can have up to 64 unexpired drafts
per case. On installations with [Request activity](request-activity.md)
enabled, request body copies follow that feature’s own retention policy.

Each review accepts up to 64 numbered pages, 16 MiB per page and 64 MiB total,
with up to 50,000 messages and 25,000 attachment references. Each attachment can
be up to 1 GiB. Staging allows up to 16 GiB per review, subject to shared
capacity and [retained evidence limits](evidence.md#creating-and-editing-records).

After confirmation, the review updates when publication finishes or fails.
The worker verifies and copies files privately before taking the case lock
for final publication. It rechecks edit access, the current delivery, original
sources and confirmed choices in that transaction. It checks retained capacity
for the new originals together. Multiple occurrences of one attachment path
use one retained copy. Only the committed import appears in Evidence.
Unused copies are cleared on completion or expiry.
New photos queue the same [checks as image uploads](analysis.md#retained-processing).
New messages trigger automatic message lead scans and daily reports when the
case has those services enabled and configured. Reused photos keep their
existing checks.

Open the imported thread under **Conversations → Instagram**.
Each thread has its own entry. **JSON source** opens the exact original object
with its JSON pointer and page checksum. The full original JSON download keeps
the text as exported, including encoding errors repaired for transcript display.
Photos are retained as image evidence, including recognized JPEGs without a filename
extension. Open a video’s Document evidence to download the original. Shared
links stay as source metadata. To add missing attachments after publication,
open the thread and choose **Supply missing files** to review its retained pages
and attach files to the same source occurrences. Restore any archived source
pages before starting that review. To move a case with an Instagram thread,
use a receiving Pandect installation that supports Instagram imports. The
encrypted case package includes the thread and its exact source links.

## Message screenshot imports

In **Images**, choose **Extract messages** to select retained
screenshots, or open an image and start with it selected. Add more screenshots
of the same direct chat and arrange them from earliest to latest. The picker
checks active case originals and uses the same limits as the upload flow below.
An exact retry keeps the app, image records, and order. When a selection includes
images from earlier reviews, Pandect sends eligible new images for extraction.
The picker and review link to the earlier reviews or to saved messages if an
earlier draft is unavailable.

To bring in new files, choose **Import message screenshots** from
**Conversations → Import messages** or **Add evidence → Import records**.
If processing is unavailable, **Add image evidence** lets you retain a screenshot
now and extract messages later from **Images**.

Select iMessage, WhatsApp, Snapchat, Instagram, or Facebook Messenger and add up to
eight JPEG or PNG screenshots of one direct chat from a phone. The form shows
the upload limits, up to 8 MiB per file and 32 MiB per import. Choose
**Prepare message review** to retain the images and start background extraction.
If you exceed the file count, choose the screenshots again within the limit.
If an upload matches an active case original, select the files again and choose
a retained image to use, or confirm **Add duplicate anyway**.
Preparation uses the case's
[configured Cloudflare vision route](cases.md#external-ai-and-hosted-search).
For recognized phone layouts across these apps, Pandect finds message regions
in the oriented image and sends numbered crops with a metadata-free overview.
The review highlights those regions and accepts additional visible message regions
from the full image. Layouts where Pandect
cannot find reliable regions use a metadata-free preview and model-suggested
highlights. Follow progress or retry failed preparation in **Processing**.
Use the back link to return to Add evidence or Conversations with your
original selection. Open **Processing → Needs review** to resume unfinished
reviews.

Screenshot extraction defaults to GPT-6 Luna. The case owner can choose a
different vision model under
[Case settings → Models by task](analysis.md#model-choices-for-case-owners).

The review shows up to 40 authored message candidates per screenshot, with source
regions and coverage notices. Check the highlights and any gaps in the visible
chat. Confirm the screenshot order and match incoming and outgoing messages to
two case people. Open a candidate to check the words or sender against its
highlighted region. When both people’s messages share an edge, check the sender
labels in the screenshot. Correct the candidate, confirm readable text from a
partial message, or exclude it. A detected bubble without a returned reading
stays available for review at its source region.

Under **Possible overlaps**, compare suggestions from neighboring screenshots.
For a pair Pandect missed, open the earlier message and select a message from
the next screenshot under **Compare with a message in the next screenshot**.
Choose **Same message** to link both regions to one message on approval, or
**Separate messages** to keep both. Resolve conflicting text, senders, or
time sources before approval. Keep one sent-time decision on the matched rows.
To clear a second decision, choose **No sent time on this row**.

When a ready candidate also appears in an export or an earlier screenshot
review, open **Match to an existing message**. Search within messages with the
same reported sender and recipient, compare the source and time details, and
choose **Confirm same message**. Resolve overlaps first. If an edit changes
the comparison or a target becomes stale, review the match again before
approval. A confirmed match adds the new retained message to the existing
entry in Conversations. Each original keeps its own source and sent-time
decision.

For each message, confirm a sent date and time with its time zone. Use the
visible sent time or paste a link to supporting evidence in the same case.
Approval verifies the retained original used for the time. If that original
is unavailable, choose another supporting source or record an estimate.
Each approval verifies up to 1 GiB of additional files cited for sent times.
For a larger selection, clear some time decisions, approve the remaining
messages, then review the other times.
A time suggestion fills the review field only when it agrees with the complete
date and clock in an unambiguous visible label.
When the sources give no sent time, enter an **Estimated date** or **Estimated
date and time**. A date alone stays a calendar day. Reviewing a candidate
keeps your status filter and page. If the decision moves the candidate outside
that view, the return notice links back to it. **Review all ready messages**
shows the selection before approval. Approval includes ready messages across
all pages and filters. Return to this review to resolve held candidates.
The participants and image order are fixed after the first approval. Retrying the same approval
reuses its saved messages. A preparation retry can supply a fresh reading of an
image that has no published messages. Once any message from an image is saved,
that image’s saved and held rows stay in their original review, including when
another import reuses the retained image. Retried and later imports link
back to that review and skip sending the already reviewed image to vision.
Reusing a retained image also reuses its original metadata work.

**View conversation** opens the existing pair at the first active saved message. Open
**Message source** to see the linked image regions, cited time source, and
who confirmed or estimated the time. See
[reading conversations](evidence.md#reading-conversations) for estimate labels
and ordering and [permanent deletion](evidence.md#permanent-deletion) for source
retention.
