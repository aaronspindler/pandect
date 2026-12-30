# People

People are investigator-maintained case records independent of login accounts.
Matching names or contact details establish neither identity nor a link.

## Investigator workflow

Open **People** in the case navigation. On smaller screens, open **Menu** first.
Owners and editors can **Add person** with at
least one name, phone number or email. All case members can filter the
directory locally by name, phone number, email, address, notes, social
platform or username. The list shows reported emails and phone numbers
alongside names. Return links retain the search and page during record changes.
The full-page edit form also links back to
the person being edited.

**Edit person** corrects name and contact details. Stale edits preserve the
draft beside newer values for **Save reviewed changes**. Records belong to
their original case.

The person page shows reported contact details. Empty social account and POI
sections start closed. Expand either section to add records. Social accounts
are listed 25 per page.
**Record details** holds saved read-only notes, name components, and timestamps.
**Related evidence** and **Related findings** appear alongside the person’s
details on wide screens and below them on narrow screens. Owner-only
**Delete person** opens a separate confirmation from the bottom of the page.

Only owners can delete an individual person after named confirmation.
Check the listed social accounts, points of interest and Sherlock records.
Changes to the person or those records require a fresh review.
Person locations, communication links and writing attributions block deletion
even when the original is archived.
The deletion page links to blocking evidence with the reported parties and
available dates or times. It also lists the Sherlock scan history that would
be removed, including site results, review decisions, and citations.
Cited originals remain in the case. Whole-case deletion removes both the
people and evidence. See [location observations](evidence.md#location-observations).

### Related evidence and findings

Details show 25 related evidence records and 25 findings per page, paginated
independently of POIs and People. **Evidence** and **Findings** beside the
person's name show counts and jump to records when available. Browse links
retain the person filter. Opening an original, a finding (including a
[sighting group](analysis.md#sighting-groups)), or its first cited source here
provides **Back to person**. This returns to the originating row with the
directory filter and each section's page intact. If you opened the person from
case search, **Back to case search** returns to the local results.
The detail view uses active evidence. Sender, Recipient, Both, and Location
labels describe explicit text-message, phone-call, FaceTime, or person-location
relationships. Direct messages show the other recorded party. Outgoing group
messages show **Group chat** without inferring individual recipients. Self-messages
appear once. Call additions and extractions retain their parent association and
exact source links.

Only a finding's cited sources establish its person association; other sources in
the run do not. Findings follow the full collection's latest-equivalent-run and
review rules. Matching names/contacts, imported participant labels, source exports,
vehicle observations, and POIs do not create evidence associations.

### Writing style

Open **Writing style** on a person record to read that person's saved writing
analyses. Owners and editors can describe the writing in a sample or compare
earlier and later samples. The workflow uses active case messages that record
the person as the sender. See [writing samples by person](analysis-communications.md#writing-samples-by-person)
for date selection, coverage, and interpretation.

Choose **Compare two writers** to assess a whole message sequence against
examples you can confirm each person wrote. The result shows which writer the
sequence favors and whether testing supports that distinction in its
conversation. See [two-writer comparison](analysis-communications.md#compare-two-writers).

Choose **Find similar writers** from People to compare pasted text or selected
originals with the whole case. You can also start from a contact’s **Writing
style** page, a direct conversation, or an individual original message.
**Attribute writing** links passages from other written sources to case people.
Expand a ranked writer's **Inspect comparison** to compare the original passages
and see the similarities and differences supporting that lead.
Find saved reports in **Processing** or on the contact’s **Writing style** page. See
[case-wide writing search](analysis-communications.md#find-similar-writers).

### Social accounts

Choose **Add social account** to record a named platform and reported username,
preserving spelling/punctuation. Optional **Source / citation** records the
reported association; ownership remains unverified.

From [Repeated identifiers](analysis.md#findings-and-related-records), a
matching username opens its row even when the list spans several pages.
**Back to comparison** returns to the cited occurrence.

Each exact platform/username pair is allowed once per person. The local People
filter includes these fields. Viewers inspect. Owners and editors edit or
confirm removal. Stale edits retain drafts, and changed removal targets need
fresh review. Deleting the person or case removes its social accounts.

#### Find accounts with Sherlock

Open **Sherlock scans** under **Social accounts**. Owners and editors can pick
one saved username or enter a new one. Supply only one username for the scan.
Choose **Run scan** when
[external services](cases.md#external-ai-and-hosted-search) are available.
Pandect sends that username to the supported public sites in Sherlock's
bundled catalogue, including sites Sherlock marks as adult. The person's name,
contacts, and evidence stay in the case. Probes use validated public IPv4
addresses. The installation admits one queued or running scan at a time, up to
12 starts per UTC hour and four per account and case. Resubmitting the same
person and username opens the active scan.

Open a result's public profile in a new tab and decide whether to associate it
with the person. A hit shows that Sherlock detected a profile for the username.
**Attach to person** records your association in **Social accounts**. You can
link an existing item in the case to support the decision. **Dismiss** records
your decision and keeps the result available to reopen. Leave an uncertain
result under **Needs review** for later. Each decision keeps the current filter
and moves to the next undecided profile, returning to **Username matches**
when none remain.
If a decision changes while you choose supporting evidence, Pandect returns you
to the profile to review the latest decision.

Repeat scans open on new and undecided profiles. **All results** shows earlier
decisions and citations, including profiles you have dismissed. A repeat hit
does not create another social account or replace an existing source citation.
**Back to Sherlock scans** returns to the history page where you opened the scan,
including after you review a profile or attach evidence.
Removing an account or changing its platform or username detaches the profile
and preserves its review history. Editing the source citation keeps the profile
attached. Viewers can inspect scan results and saved decisions.

Check **Site coverage** to distinguish a site with no match from a site Sherlock
skipped, a site that blocked the check, or a request that failed. Closed or
interrupted scans are accessible from **Processing** and from the person's scan
history. An interrupted scan becomes a failed attempt at its deadline. Queued
scans recheck external-services settings before starting, and active scans stop
at their next authorization check after the settings change. Owners and editors
can retry from the status page when external services are available again.
Completed and failed scans and their reviews travel with a case package. The
review keeps its citation when a permanently deleted source becomes unavailable.

#### Preserve public material

On a Sherlock match, choose **Preserve public material** to record an excerpt,
screenshot or document you collected. The form starts with the profile URL.
Replace it with the post URL when appropriate. **Cancel** returns to the same
result. Saving returns there too, with **View supplied material** beside the
profile. If another review changes the list, Pandect finds the current page
and switches to all results when the profile has left the pending list.
This works with external services disabled and never opens the URL.
You can leave the lead undecided. Use **Attach with evidence** separately if
you decide to associate an account.

The [intake record](evidence.md#public-profiles-and-posts) and the link to the
original scan travel with the case. An archived original stays labelled in
the history. Retained material linked to a scan prevents deleting the person
whose scan it was. A match alone does not establish account ownership.

#### Telegram post decisions

Open a [retained public channel post](telegram.md) to record why it relates to
a person. The person page links to the exact current and earlier entries,
including archived sources. A link does not identify the author or add a
social account. Retained links prevent deleting the person even after a
correction.

### Points of interest

**Add POI** preselects the person. Home, Work, and custom labels are investigator
assertions, separate from contact addresses and retained location evidence.
Pointer placement has a keyboard/form alternative. See [maps](maps.md#person-points-of-interest)
for fields, access, pagination, deletion, and privacy.

`geo.PointOfInterest` owns POIs. Deleting a person removes their POIs; retained
evidence links still block person deletion, while POIs add no deletion restriction.

## Fields and validation

At least one first name, last name, phone number, or email must contain a
non-whitespace character, enforced by PostgreSQL even for direct/bulk writes.
Unknown names are allowed; address/notes alone are insufficient.

Each record has one phone number, email, and freeform address. Phone formatting
and extensions are preserved as entered. [Call history
review](evidence.md#call-history-csv-import) compares phone numbers to suggest
person choices.
Names and contacts can repeat. Selectors distinguish matching names by
contact details and use a short record reference for remaining ties. Compare
that reference under **Record details** before linking evidence. When a
person location needs the first person, adding one reopens the location
form with that person selected. Notes remain read-only;
timestamps/admin history are not versioned evidence or identity-assertion history.

The [model](../people/models.py) owns fields/constraints. Trusted ORM callers must
call `full_clean()` for email/field validation; `save()` does not do this automatically.

## Django admin

Use `/admin/` → **People** under the [shared gates](cases.md#django-admin) and
`people` permissions. Deletion requires case ownership, `people.delete_person`,
and no protected evidence links. Existing case, notes, and timestamps are read-only.

## Migration and scope

`people` owns the person table. `socialmedia` owns reported accounts and
`geo` owns POIs and person locations. Jobs, exports and other ORM callers
enforce current case access themselves. Follow the
[in-place upgrade procedure](operations.md#upgrades-and-hosted-deployment)
for existing domain-app databases. For older databases, check the
[schema baseline](architecture.md#primary-keys-and-the-initial-schema).
