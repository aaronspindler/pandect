# Cases and collaboration

Every evidence record belongs to a case. Cases control investigator access,
collaboration, invitations, and settings.

## Investigator workflow

With a verified account, choose **All cases → Create case** and enter a name.
You become the owner. Before adding material, review the
[external services setting](#external-ai-and-hosted-search).
Opening, creating or joining a case leads to **Case overview**,
with links to pending reviews, failed work, **Review top findings**,
case workspaces, reports and **Latest records**. The case list
shows your role and any saved description alongside each name. **Cancel** on
**Create case** returns to the filtered list you came from. Owners and
editors can **Add evidence** and set up methods directly. Owners can open
**Case settings** from the header. **Case details** shows the owner, your role,
case dates and any saved description. Search results that cite the description
open its copy in **Case overview** so viewers can inspect it too.

**Search this case** finds literal text anywhere in eligible material. Choose
**Whole words** or **Match case** to narrow the results. Pandect also requests
related passages from the private Cloudflare AI Search index when enabled.
If the operator enables [passage ranking](cloudflare-search.md#passage-ranking),
Cloudflare Workers AI may compare the query with excerpts from any eligible
source in the case, including notes and unreviewed AI suggestions.
**Local only** keeps the query in Pandect. Exact search, browsing and structured
filters remain available with external services disabled. See the [investigator
interface](interface-design.md) for navigation and shortcuts.

Viewers inspect material and download originals. Editors also add/edit records
and archive/restore evidence. Owners manage access and delete people, vehicles,
or the case, subject to retained-evidence protections. Product users need no staff
status or model permissions. See [maps](maps.md) for map coverage and privacy.

Private pages are served without caching. Back and Forward recheck access
before displaying a private page. When the workspace detects a session or role
change, it clears the previous contents and offers **All cases**. A connected
case tab rechecks access as soon as the database commits a collaborator
removal, role change, ownership change, suspension or deletion. A disconnected
tab checks on the next successful poll or reconnection. Hidden tabs check
when you return.

### Transfer a case

On an [installation with case transfer enabled](operations.md#case-transfer),
the verified owner opens **Case settings → Case data → Export case**. Review the inventory
and any unfinished work that will stay on the source, then choose **Prepare
export**. Save the recovery code separately from the encrypted `.pandect`
package. Pandect shows the code once. Use **Copy recovery code** where
available and check for confirmation, or select and copy the code manually.
If you lose it, prepare another export.
Download the package from the export status page when it is ready. The source
case and unsubmitted work remain available.

Large cases use a newer encrypted package format. Check that the destination
supports version 2 and has enough capacity for the package and its expanded
metadata. Packages with investigator-confirmed conversation matches require
a destination that supports those matches. The package records which
messages were matched and who confirmed each match. See
[case transfer limits](operations.md#case-transfer).

A [travel manifest](evidence.md#travel-manifest-csv) needs a destination with
the same supported profile. Both package formats retain its rows, decisions,
reviewer and explicit person links. Verification compares every literal cell
with the packaged CSV and checks interpretations and row eligibility before
publication.

On the destination, sign in to a verified account and choose **All cases →
Import case**. Check the receiving hostname and upload limit. Upload the
encrypted package (up to 4 GiB), then enter its recovery code. Ask the
receiving operator to approve the package SHA-256 from the trusted source
before verifying an external package. Keep the upload page open until Pandect
asks for the code. If a large upload is interrupted, retry from the same page
with the same file to continue from the last saved part. Review the verified
counts and omissions. You can change the destination case name before confirming.
**Open case** leads to **Case overview**, where the new owner can open the receipt.
You can return to the transfer from the same status page during background work.
If automatic updates pause, select **Refresh status** to check the transfer and
resume automatic updates while it is still pending.

The package preserves retained original files and their checksums, active and
archived records, source links, and investigation history. Imported historical
authors keep their displayed attribution. The verified importer owns the new
case and can invite collaborators through normal case settings. External
services start disabled. Accounts, collaborator access, invitation tokens,
[weekly digests](#weekly-case-digests), provider approvals, unfinished work
and worker progress timestamps stay with the source installation.
[Graph handoff versions](analysis.md#graph-handoffs) also stay with the
source case. Download a reviewed table or manifest separately.
Case transfer rejects packages containing an Evidence chat question longer than
2,000 characters. Shortening a saved question could change its review scope.

Saved Evidence chat counts keep their search terms, scope, time zone, coverage
and related quotations. The destination checks current totals against the
imported case locally, including zero matches. Outdated counts stay unavailable.
When adding a note made a count outdated, the destination checks the earlier
count and its citations before restoring access to the note. Later searches
can still find the note while the original total stays hidden.
If the destination gets a different total or reaches the
[verification limit](operations.md#case-transfer), select **Search current
evidence locally** on the saved reply to check the current matches.

Packages preserve [selected evidence](analysis.md#choose-evidence-for-a-new-chat)
with the original document extraction, finding and saved session references.
Import checks the selection format and rechecks saved reply availability.
It rejects a reply that combines a selected review with a case-wide count.
For imported call history, transfer verifies that retained calls match
published CSV rows and any saved investigator links match the call parties.
For screenshot messages, it verifies the sent-time source checksum when the
original is included, including archived originals.
For [BagIt receipts](analysis-extraction.md#check-a-bagit-delivery), the
destination rechecks each retained ZIP, including archived originals.
It verifies the manifests, status, checksums, file totals and member links.
Each attempt, including a failed check, must cite one original document
and record local processing. The reported source stays as recorded at
the time of the check, even if someone later edits the document’s source.
The ZIP cannot authenticate that label. Missing originals keep their
receipts unavailable.

Repeated receipts for one acquisition and reported source share a check
during import. Allow up to 128 ZIP reads and 256 MiB per package, with 45
seconds of verification checked between reads and results. If the data
disagrees or a limit stops import, keep the original case and package.
Check the receiving installation’s limits and supported delivery profile
before trying again.

For [flight itineraries](analysis-extraction.md#compare-flight-itineraries),
the destination rebuilds the comparison locally from the verified emails.
Import stops if the fields or history disagree or the reader fails.
Every run, including a failed attempt, must record local processing without
a model route. When an original is unavailable, the saved history remains
withheld.

Allow up to 128 email reads and 256 MiB for these comparisons per package
and 45 seconds of verification, checked between reads and reports. Repeated
selections can reuse the last 64 parsed messages within one import. If
a limit stops the import, keep the original case and package and check
the receiving installation’s limits before retrying.

For [app order history](analysis-extraction.md#app-order-history), import
replays the extraction locally in its original document order. It checks all
pages, source regions, summaries, warnings, coverage and comparisons together,
including competing bank entries. A missing original keeps the review
unavailable. A mismatch or an exceeded [package verification limit](operations.md#case-transfer)
stops the import before publication. Keep the source case and encrypted package
until the destination has verified and opened the case.
Saved writing comparisons preserve their private pasted samples in the encrypted
package. Packages with passage author assignments require a destination release
that supports those assignments.
Packages with [event date decisions](chronology.md#review-possible-event-dates)
require a destination release that supports those decisions. They retain both
source references, competing readings and decision history.
[Assignment reviews](chronology.md#check-assignments-at-an-image-event)
require a destination release that supports them. Both versions of transfer
keep the image, both Text sources and the investigator's readings together.
Import checks their identities, timestamps, checksums and row coverage.
Only the newest review of that resource on the image may be current.
Deleting a review can leave the retained history without a current entry.
Packages with Sherlock history require a destination release that supports
[Sherlock scans](people.md#find-accounts-with-sherlock). Expired scans travel
as interrupted attempts, with the deadline recorded as their finish time.
Packages with miTrail GPS source links require a destination release that supports
[Detailed History imports](vehicle-location-imports.md#link-a-mitrail-detailed-history-export).

Case and record IDs are retained for original checksums and citations. The
destination creates a new case at those IDs and stops if they are already in
use. Retrying an already imported snapshot with the same account opens the
existing case if it remains accessible. A case package is sensitive. Server
expiry limits download and staging access. The package and recovery code you
download remain usable until you dispose of them.

### Follow-ups

Open **Case overview → Case records → Follow-ups**. All current case members
can review the list. Owners and editors can record a gap with **New follow-up**.

1. Select up to 12 active originals, choose **Add selected sources**, then
   **Review gap**. Search stays local. For a single intake record, choose
   **More → Start a follow-up** on the original. From a saved finding, use
   **Start a follow-up** to keep its exact result and item number. A cited
   [Evidence chat reply](analysis.md#evidence-chat) can hand off its eligible
   original without copying the answer.
2. Name the check and choose **Missing material**, **Conflicting matches** or
   **Unclear detail**. Choose a current, verified owner or editor and optionally
   a due date. Check the sources and confirm the gap before creating the task.
3. Open a follow-up to change the assignment or due date. **Open** includes
   overdue work. **Overdue** shows open items past the due date in the
   [case reporting timezone](#conversation-reporting-timezone), which defaults
   to UTC. A deadline stays a date. Changing timezone can change today's list.
4. Choose **Resolve follow-up**. Use **Choose completion evidence** to cite
   replacement or newly collected originals, then review the proposed resolution.
   Only **Confirm resolution** closes the task. **Reopen follow-up** keeps the
   earlier decision and its citations under **History**. An earlier resolution
   is read-only. Use **Current assignment** to return to the latest review.

If the task or evidence changed while you were editing, **Your unsaved
changes** keeps your proposal visible. Review the current assignment and
sources before entering the change again. A change in the availability of
completion evidence also requires fresh review before reopening.

For example, two replies can refer to the same missing parent. Select both
replies in one task and describe which message you need. A later import with
that identifier is a candidate. Check its contents before citing it. Conflicting
matches can remain open. A proposal, correction or import never assigns work
or resolves a gap automatically.

Every change records who made it, when, the assignee, the due date and the
status. Each source link rechecks the case and saved reference. An unavailable
version leaves a gap in coverage. An original selected by version stays
unavailable after an edit or archive and restore. Cite a newly reviewed
version separately. The task records the investigator's assessment of the
selected scope. It cannot establish that a record never existed.

Removing access also removes access to follow-up links. An open assignment to
a former editor or imported investigator shows **Needs reassignment**. Choose
a current owner or editor before resolving it. Transfers include the history
and require a compatible destination. Imports check the order of changes,
the date each retained source became available and the exact finding number.
They never grant the assignee access.
Follow-ups send no email or reminders.

### Working sets

Open **Case overview → Case records → Working sets** or follow **Working sets**
from **Important items**. All case members can read these ordered lists.
Owners and editors can create a named set, rename it or change its order.
Names are unique within the case, ignoring capitalization.

Choose **More → Add to working set** on an active original or **Add to working
set** on a finding with available citations. Choose a set or create one with
that item. One item can belong to several sets. Each set holds up to 500
distinct items. A **Full** set stays visible. If the last place fills while
you choose, the picker keeps the source open so you can choose another set.
**Move up** and **Move down** work across pages. Concurrent additions keep the
latest order and skip duplicates. If another edit changes the list before a
rename, move or removal, review the refreshed list first.

Open a title for the original or the exact saved finding. **Open original**
follows the finding’s first citation. **Back to working set** restores the
page. Archived and unavailable sources keep their place without revealing
their content. Restoring an eligible original makes its link available again.
Removing an item or an entire set leaves sources, reviews, marks and dated
notes intact. A case transfer containing working sets requires a destination
that supports them. Earlier selections remain separate and unchanged.
Transfers preserve both older flat references and saved source or finding
snapshots, including references to unavailable originals.

### Important items

Owners and editors can **Mark important** beside Findings on active evidence,
on a finding, or on a whole Evidence chat reply. Open **Important items** in
the case navigation to see the marks, newest first. For a finding, **From** names the first
verified cited source and shows its type, short record ID, attachment ID when
present, and the number of additional sources. The short result ID and item
number distinguish repeated matches in one original and in later runs.
Recent marks, Notes and the note dialog use that same source label.
The number beside **Notes** shows how many notes are saved on that item.
Choose **Open original** for the first
cited original or the finding title for all its citations. From a source or
**Notes**, use **Back to Important items** to return to its page. Sighting
proposals retain their label and show their current review outcome.

Every case member can read dated notes and see their authors. Owners and editors
can add entries while the item is marked. **Remove from Important** (under
**More** on evidence) hides the item but keeps notes at the source. Mark it
again to restore the list entry. Evidence marks and notes round trips retain
the collection's search, filters and page, as well as the reader's document
page or cited passage. Save a draft note before leaving. Eligible dated
notes are searchable as investigator annotations. Evidence chat may use a note
with its source and attribution. A new note can change an exact count. The
saved total then becomes unavailable, while the note stays accessible if the
earlier sources and citations can still be verified.

Archiving retains marks and notes for restoration, while Important hides the
archived evidence and saved findings or replies with unavailable sources.
Superseding a finding keeps its mark on the saved version. Marking a finding
leaves its original unmarked. Owners and editors can see separate counts of
marked findings and active originals before [preparing a packet](evidence.md#evidence-packets).
Permanent evidence deletion removes affected marks and notes in the reviewed
inventory. Whole-case
deletion removes all case marks and notes.

### Case briefs

Use [Case briefs](evidence.md#case-briefs) under Reports on the case overview
to prepare a handoff. Case members can read revision history and
[reconstruct an issued review](evidence.md#reconstruct-a-review). Owners
and editors can also compare a new selection without saving, save a draft,
issue a revision and download reviewed copies. Whole-case transfers and
case deletion include all saved revisions.

### Weekly case digests

Open **Case overview → Reports → Case digests** to catch up on recorded
changes. A digest stays in Pandect. Opening one reads local records without
sending email, looking up an account, running a model or starting new checks.

1. The owner chooses **Set up my digest** or **Offer digest** beside an active,
   verified collaborator. Choose new evidence, reviewed findings or both,
   a weekday for the cutoff at midnight UTC, and whether to link issued
   [case briefs](#case-briefs). Each person can have one schedule per case.
2. The named recipient opens **Case digests** and chooses **Start my digests**
   or **Decline**. The owner can see the subscription status. Only the
   recipient can read their copies. Setting up your own digest starts it.
3. After the cutoff, open the period you want. It starts at opt-in the first
   week and at the preceding cutoff thereafter. A change exactly at the
   cutoff belongs to the next period. Dates use your display timezone.
   The weekly boundary stays in UTC, including across daylight saving changes.

**New evidence** uses the time the original was added, regardless of when the
event occurred. **Reviewed findings** shows decisions on individual items,
including repeated reviews, with the reviewer and decision time. Open the
linked record to check the underlying source and any later changes. Use
**Back to digest** to return to the entry. Issued briefs link to the exact
reviewed revision. Drafts, private notes, whole-run reviews and decisions
on report-only items are excluded.

The worker selects the newest 20 entries per topic retained when it prepares
the digest. A plus sign means there were more. Records deleted before
preparation or committed after selection can be absent. A digest keeps
references, so an archived, removed or unverifiable entry may become
unavailable. Restoring an original after the cutoff makes it available in
**Evidence** again. It stays unavailable in the earlier digest because the
restoration cannot confirm its state at the cutoff. The same rule applies
to a finding that depends on a restored export. Opening a digest checks
current case access and the retained links. The original reader checks file
availability. The work indicator shows whether shared processing was still
underway when the digest was prepared. Check **Processing** for current
progress. [Delivery problems](background-tasks.md#weekly-case-digests) have
a separate retry.

Use **Stop my digests** to opt out. Withdrawing an offer, stopping delivery
or removing the collaborator clears that subscription and its copies. Changing
the collaborator's account in Django admin also clears them. Changing just the
role preserves them. The originals, decisions and briefs remain. A new schedule
requires a fresh opt-in, including after rejoining. Offers, subscriptions and
digests stay on this installation and are included in the case deletion review.

## Case settings

**Case settings** opens with **Case details**, where owners can edit the
case name. **Case access** follows with collaborators and invitations.
If a name edit conflicts with a newer save, the form retains the draft and
shows the latest saved name for
**Save reviewed changes**. The section links also take owners to **External
services**, **Conversation reporting**, **Models by task** and **Case data**. Role
and invitation forms return to the relevant part of **Case access**.

**Case data** offers **Export case** when case transfer is available. **Delete
case** opens a named confirmation listing affected records, including archived
evidence, linked social accounts and points of interest, chats and Important
item notes. Counts for unfinished Instagram imports and staged files appear
without exposing draft contents. Pandect rechecks the reviewed inventory at
confirmation. If it has changed, review the updated inventory and confirm
again. Larger deletions continue in the background. The worker rechecks
the same inventory before removal. If it changed or an older request lacks
a review signature, Pandect stops deletion and restores access for a new review.
**All cases** links the owner to the deletion status while the worker processes
it. Case access is suspended during that time. If processing stops before it
commits, the case and its records remain. After 45 minutes the owner can
review the current inventory and choose **Retry deletion** on the status page.
There is no in-app undo after deletion completes. User accounts remain. See
[operations](operations.md) and [evidence](evidence.md) for storage and backup
limits.

## External AI and hosted search

**External services** starts **on** for new cases and **off** for
[imported cases](#transfer-a-case). Upgrades preserve an existing switch
setting. The operator's [air-gap setting](operations.md#air-gap-mode) overrides
every case without changing that preference. During air-gap mode the owner can
choose **Keep blocked after air-gap mode ends** or **Allow after air-gap mode
ends**. Saving this choice cannot lift the installation block.

Owners can open **Case settings → External services → Configured destinations**
to review recipients and what they may receive. The case switch applies to
all optional external services together. Use **Models by task** to choose AI
models and reasoning effort. When direct search is configured,
Pandect automatically uploads eligible text and filter metadata to one private
index per enabled case with text. This includes notes and unreviewed AI
suggestions. Evidence chat labels unreviewed suggestions as hypotheses.
Search never uploads original files to the index.
See [indexed material](cloudflare-search.md) and
[Evidence chat context](cloudflare-agent.md#investigation-and-recovery).

**Disable external services** stops new requests for model processing,
hosted search, Evidence chat, external geographic lookups, browser map tiles,
public account scans, and invitation email. Re-enabling services creates a
new settings revision. Requests tied to the old revision need a fresh check
before any further transfer. Saved results, chats, originals and local
processing remain usable. The provider's retention rules still apply to data
already sent. Pandect retains the private index and reconciles changes
against it when services resume at the same destination.

The owner can separately choose **Delete search index**, review the current
Cloudflare destination and confirm. This stops semantic search immediately while
preserving local records and exact search. **Remote deletion pending** remains
visible until Cloudflare confirms removal. A blocked transfer waits for permission.
If services are on, turn them off and back on to request a fresh index. If they
are already off, enable them to rebuild. Repeated saves cannot create a second
replacement. Older staging copies need separate operator review.

The installation keeps using its configured
[private media storage](operations.md#private-cloudflare-r2-media-storage),
including R2 reads and writes. The operator controls account verification
mail and the optional [request audit](request-activity.md) separately.
That audit can retain uploaded files even after the case is deleted.

On upgrade, Pandect retains earlier destination approvals as history. Resubmit
unfinished external work if its old approval no longer matches the current
execution settings.

## Conversation reporting timezone

The case owner can select a named timezone in **Case settings → Conversation
reporting**. It defines the day boundaries for every investigator
using **Daily breakdown** and for [overdue follow-ups](#follow-ups). Both use UTC
until the owner chooses a timezone.

To analyze existing and future one-to-one conversations, the owner can enable
**Automatically analyze daily conversations** when the message-session model
is configured and external services are enabled. Pandect sends message text,
reported sender identifiers and source references through that route.
Turning off automatic reports stops new daily requests. Case members keep
access to counts and current saved reports. Turning off external services also
stops new requests. See [Daily breakdown](evidence.md#daily-breakdown).

**Automatically look for message leads** is a separate choice in the same
form. It can send existing and new message text, reported times and participant
references to the configured model. Both automatic options start off for new
cases. When upgrading from per-destination approvals, the
[case settings migration](../cases/migrations/0019_case_external_services.py)
preserves automatic message leads for enabled cases with a matching grant
from the current owner. See [automatic message leads](analysis-communications.md#automatic-message-leads).

## Account settings

Use **Theme** in the sidebar, the compact case **Menu** or the account header
to follow the system appearance or choose **Light** or **Dark**. This preference
is saved in the browser and shared by its tabs. Without browser storage the
choice lasts until the next page load. Without JavaScript the system decides.

The Account link opens email, password, and timezone settings. When you open it
from a case, **Back to case** restores its filters and page, including the current
page of a Processing history section or report. Call reports retain the selected
participants, and vehicle reports retain the selected duplicate row. Sherlock
scans restore the results filter, results page, and scan history page. Readers
also retain a selected conversation message or search match, a trip observation
page, a document page, a cited text passage, or a recording interval. From a
filtered case list, **Back to all cases** restores the list filters and page.
**Sign out**
opens a separate confirmation. Verified secondary
addresses offer **Make primary**; unverified addresses offer **Resend verification**.
Removing secondary addresses requires confirmation. Address changes follow
allauth's verification/authorization rules.
Invalid password-reset links use plain recovery guidance and a direct new-reset
action; valid links retain allauth's password form and confirmation behavior.

Times and date/time fields default to the device's IANA timezone, detected by
JavaScript and stored in the `pandect_timezone` cookie. **Account → Timezone**
saves an account preference across devices, including without JavaScript.
**Automatic** resumes device detection. Pages use UTC until a timezone is known.
With JavaScript, search the zone list or choose the device zone and check the
preview before saving. The account setting affects only your display and forms.
Labels reflect the date's daylight-saving offset. Ambiguous/nonexistent local
form times require review.

Timezone preferences affect presentation and form interpretation, not stored
instants, originals, or source-export interpretation. Downloads retain recorded
timestamps; analysis grouped explicitly by UTC hour/weekday keeps that basis.

## Invitations

In **Case settings → Case access → Invite collaborator**, enter an email and
choose Viewer (default) or Editor. Recipients need an account with the invited email verified.
`PANDECT_ALLOW_SIGNUPS` defaults to `true`; closed registration requires an
operator-provisioned account. Invitations do not bypass registration. Acceptance
requires POST and resumes after sign-in/verification; opening a link grants no access.

Links expire after seven days. **Edit role** changes a current member's access.
**Change role and resend** for an invitation sends a replacement link and
invalidates the previous token. Owners can also resend or revoke an invitation.
Invite mail uses shared owner, case, recipient, and installation limits, with a
one-minute resend cooldown. A limited action keeps the pending link and access
role. If delivery fails, the invitation stays pending. Check
[external services](#external-ai-and-hosted-search) and the installation's
[mail configuration](operations.md#invitations-mail-and-private-logs) before
choosing **Resend invitation**.
Sent invitations show that acceptance is still outstanding. Delivery failures
and expired links remain visible. Accepted and revoked records appear under
**Invitation history**, 25 per page. `PANDECT_PUBLIC_ORIGIN` supplies email link origins.
Unavailable invitations explain the needed recovery. Email-management and account-
switching actions appear for an invited-email mismatch. Signing in with another
account resumes the invitation. For expired or revoked links, ask the case owner
for a new invitation.

Records retain token digests. Valid anonymous invitation links can resume from a
short-lived signed browser cookie. Account sessions can also retain continuation
URLs. Treat these values as secrets and keep them out of logs. Acceptance
rechecks expiry, revocation, verified recipient, and case state under a case lock.
Replay cannot duplicate membership or restore revoked access. Existing roles
are preserved. Invitations to owners or
current members are rejected. Membership changes never transfer ownership or add owners.

## Data model

A case has one required owner. Product creation requires a name; trusted ORM/admin
callers omitting it receive `Case #<UUID>`. Descriptions remain read-only. Status
and ownership transfer are unimplemented. [Models](../cases/models.py) own fields
and constraints.

`Case.additional_users` uses `CaseMembership`: required case/user and `viewer`
(default) or `editor` role. PostgreSQL enforces unique case/user pairs and valid
roles. Model validation/admin reject owner membership; no cross-table database
constraint enforces this. ORM callers must call `full_clean()` before saving.

Case deletion cascades to memberships, people, vehicles, and evidence, with
post-commit file cleanup. A deletion stops if it would affect a related record or
file linked outside the case. Deleting a collaborator removes memberships and retains
cases; protected attribution, including uploads/invitations, may block account
deletion. The owner foreign key uses `PROTECT`, including admin/queryset deletion.

## Django admin

The operator console is titled **Pandect administration**.
The installation-wide [request history](request-activity.md) lets Django
superusers inspect requests, including exact case search terms and uploaded
content, regardless of case membership. Case and evidence deletion leave
independently retained request records available until a superuser deletes them.

Open `/admin/` → **Cases**. Scoped administration requires active staff status,
a currently verified email address, global model permissions, and current case
access. Superusers also need case access. Membership grants no global permissions.

Anonymous admin sign-in requests redirect to the normal allauth sign-in flow,
including email verification and shared authentication rate limits. Losing the
last verified address closes admin access in existing sessions. Use the email
settings page to verify an address and regain access.

Domain inspection requires `view_<model>` or `change_<model>` and any case role.
Creation requires `add_<model>` and owner/editor access; editing requires
`change_<model>` and owner/editor access. Permission names use the owning app,
such as `people.add_person` or `document.view_documentevidence`. See the deletion
rules for [people](people.md#django-admin), [vehicles](vehicles.md#django-admin-and-authorization),
[evidence](evidence.md#permanent-deletion), and [saved chats](#delete-an-evidence-chat).

Lists, searches, direct/history/deletion URLs, submitted cases, and inline IDs
are scoped server-side. Revocation/downgrade affects subsequent requests in
existing sessions. Person and Vehicle saves and Case membership changes lock
the case before persisting changes. Records cannot move between cases.
Delete large cases through **Case settings** to queue the work. Bulk actions
are disabled except for
[debug-only superuser evidence deletion](evidence.md#django-admin).
[`CaseScopedAdmin`](../cases/admin_access.py) implements these gates, with the
following case/membership rules:

| Operation | Case requirement | Global permission |
| --- | --- | --- |
| Create | The signed-in user becomes owner | `cases.add_case` |
| List, inspect metadata/history | Owner, viewer, or editor | `cases.view_case` or `cases.change_case` |
| Add collaborator | Owner of saved case | `cases.change_case` and `cases.add_casemembership` |
| Change collaborator/role | Owner of saved case | `cases.change_case` and `cases.change_casemembership` |
| Remove collaborator | Owner of saved case | `cases.change_case` and `cases.delete_casemembership` |
| Delete case | Owner | `cases.delete_case` and contained-model deletion permissions |

Owners need `cases.view_casemembership` or `cases.change_casemembership` to inspect
membership inlines. Superusers assign permissions through user and group admin
and manage global account records, passwords, and email verification. Delegated
staff can inspect user, group, and email records when granted the relevant model
permissions. Case deletion also requires permissions for contained records, such
as `people.delete_person` and `vehicle.delete_vehicle`, as listed on confirmation.
The admin confirmation covers the owner's case review and the exact records
in that cascade. If either changes, review the current case again.
Account deletion summarizes the selected accounts. Retained case records can
block deletion. The confirmation includes details of those records only when
the operator currently has access to their cases.

Choose **Add case → Save and continue editing**. The server assigns ownership.
Existing case details are read-only in admin. To rename a case, use
[Case settings](#case-settings). The owner-only inline adds existing users,
changes roles, or removes members subject to model permissions.
Memberships have no standalone admin. Viewers/editors cannot mutate cases or
memberships even with global permissions.

### Delete an Evidence chat

Staff case owners with `core.delete_evidencechat` and the chat's view or change
permission can open **Core → Evidence chats**, select a chat, and choose
**Delete**. Review the chat's case and deletion counts by record type, check the
confirmation box, and choose **Permanently delete chat**. Deletion permanently
removes the chat's replies, saved source records and citations, request
accounting, and any Important marks and notes attached to those replies. Wait
for queued or running replies and approved extractions to finish before
deleting. Original evidence and saved extraction results remain in the case.

### Read-only inspection

Staff with the model's view or change permission can search and inspect records
in their accessible cases. Invitation inspection also requires case ownership.
Saved Evidence chats have an [owner-only delete action](#delete-an-evidence-chat)
on the inspection page.
Use the case workflow for approvals, retries, edits, and current evidence.

| Admin section | Records available for inspection |
| --- | --- |
| Cases | Activity revisions and owner-only invitation status |
| Core | Analysis batches, runs, results, findings, sources, reviews, request accounting, artifacts, and extraction metadata. Evidence chat, Important items, retained selections, and case search index metadata. |
| Geo | Import batches, points of interest, and saved trip processing and provenance |
| Phone | Communication context, conversation grouping, requests, and saved sessions. Call attachments appear on the associated call. |
| Social media | Reported accounts |

These pages show status, identifiers, dates, and provenance where applicable.
Open import rows, trip observations, and session messages in the linked case
workflow. Read file contents, transcripts, and findings in their case readers.
Invitation digests, private storage keys, model payloads, and search vectors are
omitted from inspection. Conversation pair revisions are internal processing state.

Run the [worker diagnostics](background-tasks.md#failure-inspection-and-recovery)
or [file cleanup recovery](evidence.md#private-storage-and-deletion) for operational issues.
Queue records, pending file cleanup, and temporary evidence deletion reviews
have no admin lists. Read-only records can still be removed by an authorized
parent deletion when the existing lifecycle rules call for it.

## Scope and migration

The initial case, membership, and invitation schema depends on the configured
user model. Follow the [upgrade procedure](operations.md#upgrades-and-hosted-deployment).

`cases.permissions` scopes product requests independently of staff/model
permissions. Requests and [background analysis](analysis.md) must check current
access. Pandect provides no public case API or in-place ownership transfer.
