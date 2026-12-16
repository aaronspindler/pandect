# Cloudflare investigation Worker

Evidence chat runs one Cloudflare Agents SDK Durable Object per turn. Pandect
dispatches each bounded step with opaque case and turn IDs and a short-lived
signed capability. The Worker chooses the next operation and requests a configured
model decision through Pandect's turn-scoped AI Gateway broker. The broker loads
verified excerpts and context, checks current external service policy and caller access,
and accounts for provider usage. The Worker receives the proposed decision and
invokes its typed action. Only Pandect can publish a reply.

## Configure the private route

Use Node.js 22.12.0 or newer for the locked Wrangler version. From
`cloudflare/investigator`, run `npm ci`, `npm test` and `npm run check` for
the protocol tests and local dry-run bundle.
Configure an operator-owned HTTPS Worker route. Wrangler disables workers.dev,
preview URLs and observability.

Set the same random `PANDECT_AGENT_SECRET` of at least 32 characters on the
Worker and Pandect web and worker services. Set `PANDECT_ORIGIN` on the Worker
to Pandect's canonical HTTPS origin with no trailing slash. On Pandect, set
`PANDECT_AGENT_URL` to the exact Worker URL ending in `/step`. Evidence chat
also needs the AI Gateway model and enabled external services. Related search
uses the case's private AI Search index. Routing approvals from older turns
remain available as provenance.

Worker callbacks require inbound HTTPS access to the Pandect web service at
`/cases/<case-uuid>/chat/agent/<turn-uuid>/`. Keep credentials, request and
response bodies out of proxy and Worker logs. The route requires a signed token
bound to the case, turn, delivery, external-services revision, Agent URL and
configured AI Search destination, including the optional passage ranking
gateway and model. Resubmit interrupted turns after a destination
change or upgrade to the expanded search scope. The route rejects browser
cookies as authorization. Keep public Agent SDK routes and browser WebSockets
disabled. Durable Object RPC is invoked only after the Worker verifies Pandect's
service credential. The Agent stores no transcript, source text or answer in its
Durable Object. Pandect persists the canonical turn, exact source locators,
usage, decisions about proposed work and the processing cutoff.

One dispatch can make two successive callbacks. Pandect allows 390 seconds
for the dispatch. Each Worker callback waits up to 180 seconds and gives model
requests a shared 150 seconds from callback entry, leaving time to validate
and save the result. A retry uses the remaining time after a one-second wait.
The next callback gets a fresh deadline. Keep ingress timeouts in mind when
configuring the route.

Each model attempt can use up to 4,096 output tokens, including reasoning,
subject to lower route limits and the remaining question budget. Unknown usage
continues to count against the budget. A failed attempt leaves room for a retry
and verification on a fresh question. Complex answers may need a narrower
follow-up if they exceed this per-request limit.

## Investigation and recovery

An ordinary question records the state of processing and search indexing at its evidence
cutoff. Indexed passages can support an answer while other passages are queued
or failed. The saved answer keeps that coverage notice after indexing recovers.

An ordinary turn may perform five material lookups. Each search checks local
exact text and asks the case's private Cloudflare index for related passages.
With [passage ranking](cloudflare-search.md#passage-ranking) enabled, one
lookup can use one additional model attempt to compare the query with
locally verified excerpts from any eligible source. This shares the turn
budget and records Workers AI usage separately from answer generation.

Chat interleaves evidence and interpretations. It can reserve the first
two of six related citations for a reply and its context or for two
independent supporting passages. Each selected reply keeps its nearest
context when there is room. If every slot fills with previews of distinct
sources and the top exchange contains just two messages, Chat can keep them
together. It leaves repeated windows in place for overlap checks.
Remaining slots go to previews and then nearby dialogue. Other conversations
in the same ranking get a turn before another chunk from the same exchange.
Metadata can match directly.
Only explicitly quoted entries from a weaker passage can become individual
citations. Each citation opens its own source and version.

On the default native Workers AI Llama 3.3 70B route, Pandect supplies
the expected JSON schema for each model step. Resubmit interrupted turns
created with the previous response format. Pandect accepts a decoded object
or a JSON response string. The selected action must still be permitted.
For a model request for clarification, Pandect asks which source, event or
time period to focus on. It keeps unverified statements out of that prompt.
Specific scope and date questions from Pandect keep their original wording.
A cited record number must refer to a supplied window. An inaccurate offset
can be corrected only if the exact quote has one position in that window.
A second request gives each quotation its original window number and
origin. For each claim the model checks whether its own cited passages
establish it, contradict it or leave it unstated. It also checks whether
the claim answers the question or one part of it. A nearby value can
describe a different property of the same subject. In the same request,
the verifier identifies the requested detail in the proposed answer and
the supporting phrase in its own quotations. Each phrase is limited to
120 characters. Pandect checks the answer against the draft ignoring case
and requires an exact supporting phrase. When the answer appears literally
in a quotation, the selected phrase must include it. A paraphrase or
translation may use different words. The original citation and offsets
are unchanged.

A claim requires a stated detail, affirmative support, a responsive answer
and all cited windows in that review. Missing or malformed verdicts fail
validation. A model can still misread a relationship or withhold a valid
answer. Inspect the cited wording and context.
Only cited claims can carry a model's answer. Pandect supplies any
next-step guidance itself, including when no sources match.

Only bounded, locally verified excerpts enter the model request. The Agent can
also open passage offsets, follow cited originals or check narrative
relationships. Search covers active case material, including saved analysis,
investigator notes, legacy notes, review reasons and AI suggestions. Pandect
labels claims citing an unreviewed AI suggestion as hypotheses and identifies
shared original records. Repeated interpretations of one original cannot
establish independent corroboration.

Search also includes individual AI suggestions saved only in reports, such as
topic proposals and session summaries. Each opens the exact report item and
retains its cited originals. Uncited suggestions provide no independent source.
These items stay out of the ordinary Findings list. Exact report counts exclude
field headings, instructions and placeholders.

Unquoted `type:`, `on:`, `from:` and `through:` filters apply to context,
lookups and citations. Invalid or conflicting filters prompt a clarification
before Pandect reads prior replies, searches or calls a model. A filtered turn
leaves out prior reply prose. Pandect verifies source membership in the
requested scope before using context. Date-filtered links preserve the question's
time zone when another case member opens the matches. Notes,
reviews and saved reports use their creation dates.

For a question such as “How many messages mention the airport?”, Pandect
infers **airport** and searches message bodies only. Quotation marks preserve
an explicit phrase. Pandect counts distinct matching records and occurrences
locally, ignoring case and matching anywhere in the text. The reply shows the
term, scope and coverage. **View all exact matches** opens the scoped case
search. Edit the term and choose **Search locally** to try another phrase.
Neither action sends another query to Cloudflare. Related passages appear
separately and never contribute to a total. For a related message, the reply
shows its reported sender and time outside the quotation. A date without a
time keeps its original calendar day. Missing text limits the result to
available material. Each retained extraction is a separate searchable record.
Large counts resume in the local task queue using a signed cursor bound to the
case, investigator, query, filters, revision and original cutoff. The cursor
stays in Pandect. The reply shows progress until the final batch. Local queries
have a 45-second budget per delivery and respect tighter database limits.
A failed local query produces no count. If the evidence
changes, run the search again against current material.

Disabling external services stops new Chat investigations. Saved replies and
local case search remain available. A ranked search outage leaves the local
search usable and the reply records that coverage gap. An explicit index
deletion stops related lookups. If external services remain enabled, new Chat
investigations can still use local exact matches and the configured Agent.

Each claim in an ordinary reply or a population review's representative summary
is checked against its quoted passages and assessed separately for support.
Claims that fail verification are withheld. The population review still retains
its full record of verified matches and gaps. Usage and search limits
produce a coverage-limited reply. Pandect starts a population review only when
the investigator explicitly requests it. The Agent's `full_review` action asks
the investigator to submit that request when bounded search cannot support a
population-wide answer. An authorized
population review prepares its source manifest in batches of up to 64
candidates. Each delivery saves the position and checks the case's evidence,
findings, people, vehicles and image revisions. If a revision changes during
selection, the review stops. **Retry question** rebuilds the pending manifest
at the original cutoff. Review and counts begin only after selection finishes.
Pandect checks the cutoff when selecting and rereading evidence. This
excludes records restored after submission, including call parents, retained
exports and contributors to derived findings and passages. These checks cover
imports cited only by older findings and every message behind timing and
writing reports, including messages outside the citation sample. A screenshot
message needs at least one active, verified image. If evidence confirmed its
time, that evidence and its source export must also remain active. An estimated
date needs no separate source. Ask a new question to include restored evidence.
For an explicit quoted-term review,
the Agent searches eligible values in each authorized window. Pandect verifies
the first four eligible Unicode offsets per window, including a report of zero
matches, against the frozen source. A missing or inconsistent offset stops the
review. Unreadable entries appear as gaps. New Evidence chat context identifies a
date-only message by its source calendar date and shows that no time was
supplied. Structured counts include it in undated totals and disclose
uncertainty when a count requires an event time. A proposed PDF extraction
requires investigator approval and resumes the same question using the original
cutoff plus that separately dated result.

For [selected evidence](analysis.md#choose-evidence-for-a-new-chat), the
confirmation binds the case, requester, chat, route and exact source versions.
Pandect saves the selected entries and the new turn together. Agent v1 starts
at the review step with the frozen entries. Selected evidence v1 uses the
existing review and citation checks, skipping population discovery, case
search, tools, counts and prior reply context. Each dispatch, retry and
publication rechecks the whole selection, including the saved message range.
An unavailable entry stops processing. The reply shows the review version,
model usage and coverage for the selected entries.

Worker and Gateway failures need attention. Retry from the reply to keep its
cutoff and consumed budget. Inspect the delivery in the application environment.

```sh
python manage.py recover_evidence_chat TURN_UUID
```

For a queued or running turn, the command displays a delivery token. Only
after confirming that the worker stopped, queue a replacement with that token.

```sh
python manage.py recover_evidence_chat TURN_UUID --confirm-interrupted DELIVERY_TOKEN
```

Stale callbacks cannot advance a replacement delivery. Revoking case access
or disabling external services stops further transfers. Ask again if an
interrupted review lacks recorded investigator intent, used earlier literal
matching rules or interpreted a labeled count or quoted search using a model.
Published reviews retain their saved provenance.

See [Cloudflare Agent routing](https://developers.cloudflare.com/agents/agent-class/routing/).

For per-turn cost estimates, set `PANDECT_AI_PRICES_USD_PER_MILLION` to a
JSON object keyed by the configured `provider/model`. Each value is a pair of USD
prices per million input and output tokens. Pandect pins those rates at dispatch
and calculates the estimate from reported token counts. The usage panel identifies
unpriced requests. Estimates use ordinary input and output rates. Contract
discounts, cache pricing, storage and Worker charges appear on the provider bill.
