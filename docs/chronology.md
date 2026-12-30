# Chronology

In the case navigation, open **Chronology** to see the **Daily timeline** on the
latest date with activity. Scroll down for older dates or up for newer dates,
skipping empty days.
**Go to date** opens the exact date, even if empty. **Older dates** and
**Newer dates** also work without scroll loading.

Daily timeline and Recorded chronology use the same calendar dates in the
account or browser timezone. Date filters follow that timezone’s clock changes,
including summer time for a name such as `CET`.
If a historical clock change crosses midnight twice, each entry appears on
its displayed local date, even when that date has two separate time intervals.
A conversation or trip spanning both intervals appears once on that date.
**Show UTC times** changes the clock while keeping the selected local day.

On narrow screens, **Unplaced evidence** also includes time claims and
**Date references** opens extracted dates.
Use the Chronology views links to switch between the daily timeline,
[activity calendar](#activity-calendar), recorded
chronology, unplaced evidence and time claims, and extracted date references.
Opening **Recorded chronology** from a day sets both date filters to that day.
While scrolling, use **Recorded events** beside a date to open that exact day.
Switching back from a single-day range reopens that date. Both links keep your
local or UTC display choice. **Back to daily timeline** returns from a linked
original, conversation or trip to the same day, page and entry.

## Reading a day

Entries run earliest first, with 25 per page after grouping. Each links to its
original or the saved grouping and supporting records. The timeline uses active
evidence. Open circles mark **Collected** entries for acquisition times. Filled
circles mark other entries. Read the label beside each entry to distinguish
a reported time from a grouping such as a possible trip. An original with a
collection time but no known event time also appears under **Unplaced evidence
and time claims**.

| Entry | How to read it |
| --- | --- |
| Inferred session | Opens the exact saved inferred session for the reported people. The first message on the selected day determines its position. Multi-day sessions distinguish the day's messages from the full session. Summary previews label full or partial coverage. Without a saved summary the preview quotes the first message on that day. Distinct overlapping sessions retain a **Multiple groupings** label. |
| Message or call | A timed message outside a valid saved session has its own row. Phone calls and FaceTime show the reported start and a calculated end when the original supplies a duration. |
| Possible trip | Shows the vehicle, first and last reported places and times, and the number of supporting observations. Overnight trips appear on each day they overlap. Open the trip to inspect its observations. |
| Location observation | Shows the reported place and any person or vehicle explicitly linked to it. Individual vehicle observations remain visible when a current trip does not cover them. |
| Collected | Shows the source's recorded collection time. For example, a photo collected on Tuesday appears as **Collected** on Tuesday. A source with both an event time and a collection time can have two entries. |

[Imported calls](evidence.md#call-history-csv-import) can show a source line,
reported identifier, or **Unknown caller** when a party has no person link.
People filters use the explicit investigator links. Calls held in import review
for an unresolved timestamp do not appear in the dated timeline.

Only timed originals and their saved [conversation
sessions](evidence.md#sessions-and-summaries) or [possible
trips](analysis-locations.md#automatic-vehicle-trips) place events on the timeline.
Upload times and extracted date strings cannot establish when an event occurred.

## Activity calendar

Choose **Chronology → Activity calendar**, select a conversation, a vehicle
or both, and choose **Show week**. The week runs Monday through Sunday.
Select a date to keep it highlighted. **Previous week** and **Next week**
keep the weekday and both sources. The calendar uses the local timezone
shown above the counts. Day links keep that timezone, even if the browser
timezone changes. **Show UTC times** adds UTC clock readings to the local
hours without moving anything to another day.

- Use the source labels to distinguish same-name groups. Conversations,
  vehicles and citations follow the [Investigation graph](analysis.md#case-groups-and-group-list).
  The calendar counts messages and observations, including records outside
  sessions and trips. Open a count to inspect **all** originals for that
  source and date, including copies, estimates and exact citations.
  **Back to activity calendar** returns to the selection. These links
  use the same UTC boundaries as the Daily timeline, including a clock
  change across midnight or a zone name such as `CET` in summer.
- A grouped message counts once on each day with a recorded member. The
  earliest recorded instant on that day supplies its hour. A date without
  a time stays on the reported date and adds no hourly activity.
  Investigator estimates count separately, once per grouped message per
  estimated day. Use the **unknown dates** links for originals that cannot
  be placed.
- **Cited** counts distinct originals cited by eligible current findings
  across all pages. Several findings can cite the same original. A single
  grouped message can include several cited originals.
- The hourly tables use the actual clock. On 8 March 2026 in
  `America/Toronto`, the 02 column shows a skipped hour. On 1 November,
  two readings of 01 appear with their separate UTC offsets. Shortened
  hours show their local start and duration. Move through the table with
  the arrow keys after focusing its scroll region.

The calendar works locally with external services disabled. It shares the
graph's request and grouping limits and checks up to 50,000 active originals
per selected source per week. If a limit stops the comparison, no partial
totals appear. Use **Daily timeline** to inspect available records.

### What coverage means

Zero retained records can coexist with unknown collection coverage. A
completed import, filters, a trip, and the earliest and latest records
cannot establish continuous reporting. **Reported** means a source claims
collection throughout the displayed interval. **Partial** means the claim
covers only part of it. Outside the interval, coverage stays **Unknown**.
Even a covered hour with zero records cannot prove inactivity.

The calendar recognizes one explicit collector statement retained as a
[Text original](evidence.md#investigator-workflow). It must describe the
entire export and identify its exact bytes by the lowercase SHA-256 digest.
The two lines below show the supported wording. The UTC start is inclusive
and the end exclusive.

```text
Continuous collection for export SHA-256 <64 lowercase hexadecimal characters>
From 2026-11-02T05:00:00Z until 2026-11-04T07:30:00Z
```

Retain the supplied statement unchanged with its source. Never construct
one from the dates on the export. The calendar requires a single matching
active statement and a single unambiguous active export for the selected
source. Manual records, mixed exports, ambiguous copies and unsupported
wording leave coverage unknown. Open both originals under **Collection
coverage** to assess the claim. The checksum identifies the file. It
cannot establish whether the collector's statement is true.

## Compare times

To check how far apart a call and a vehicle observation were, open **Daily
timeline → Compare times**. The list keeps earlier comparisons. Owners and
editors can choose **Browse document checks** and open **Extract document
text** for a statement. Review the [reported
transactions](analysis-extraction.md#reported-transactions) on a statement
page and choose **Compare times** beside the line.

1. Check up to six activity lines in that extraction. Set the display timezone
   and an inclusive window from 0 to 1,440 minutes. Only bank activity lines
   are eligible. Pandect still verifies every original in the extraction,
   including any app order history.
2. Choose one timed phone or FaceTime call, then one individual observation
   from a current possible trip. Each picker lists 25 records per page.
   **Filter by date** follows the comparison timezone. **All dates** lets
   you compare across midnight. Each filter applies only to that picker.
3. Review the original readings. **Previous source** and **Next source**
   change the selected item. **Open selected source** shows the call, the
   observation or the exact line on the original PDF. **Back to time
   comparison** returns to that step. The [replay controls in
   RedEye](https://github.com/cisagov/RedEye) inspired this navigation.
4. **Save comparison** retains the selection, reviewer, method, window and
   timezone. Viewers can reopen it and **Download comparison** as JSON.
   A repeated save by the same reviewer reopens the existing comparison.
   A changed selection needs another review.

The interval runs from call start to observation, in either order. It uses
elapsed time in UTC, including across clock changes. A call's calculated end,
a vehicle's receipt time and a whole trip's endpoints cannot replace the selected
readings. Equal times leave the order unresolved. An observation during a call
cannot identify who was travelling or connect the two events.

A statement's authorization and posting dates stay separate. Follow the
statement lines in source order after the two timed records. Their position
in the review says nothing about when they occurred within a day. Related
purchases, replacements and refunds are never added together. The comparison
uses no external service and starts no processing.

**Coverage.** Only the selected pair is tested. Zero pairs within the window
can coincide with missing telephone rows, a partial extraction or a large gap
between samples. Review the import and the trip before drawing a conclusion.
The picker uses the same verified groups of 2–64 observations as trip
citations. Larger trips remain available in **Trips**. Untimed calls and
unpublished import rows cannot supply a comparison clock.

**History.** The original statement cells, call and exact trip generation
remain linked. Pandect verifies the bytes of the extraction inputs and the two
clocks' source files when present. They share a five-second verification budget.
If verification is busy, retry. A changed or archived source, a missing page,
a different highlighted cell, a newer successful equivalent extraction or a
superseded trip leaves the reviewer and scope visible and withholds the readings
and download. Refreshing trips preserves cited snapshots. A new generation or
extraction needs a new selection. Permanent deletion includes dependent
comparisons in its
[review inventory](evidence.md#permanent-deletion). Case transfer checks the
retained selection against its source versions before publication. This
includes related statement pages and the ordered observations and endpoints
of a current trip. Historical trip snapshots retain the readings saved at
the time.

### Timing checks

In the [generated case](../core/evidence/tests/test_time_comparison.py), the
09:02 UTC call lasts 11 minutes. The first sample at 09:07 is five minutes
after its start. A four-minute window gives zero matches even when the
telephone import held a row and the largest sampling gap was 22 minutes.
The 13 December authorization, 14 December posting and 19 December refund
cannot be placed relative to the evening call. A separate arithmetic control
supplies noon at −05:00, 478 minutes after the morning call. The supported
statement layout supplies no such time.

### Van 7 clock test

This [separate fictional trial](../core/evidence/tests/test_clock_readings.py)
compares two clocks. It changes no case records. Two matching tests bracket
the camera sighting. An investigator confirms that each pair refers to the
same gate test. Both clocks report minutes at UTC+00:00 on 13 December 2026.

| Purpose | Camera line and reading | Controller line and reading |
| --- | --- | --- |
| Before | 1 · 17:45 | 1 · 17:52 |
| After | 4 · 18:08 | 3 · 18:15 |
| Independent check | 3 · 18:01 | 2 · 18:08 |

At the **recorded** 17:56 on camera line 2, the roster's 18:00 handover
lies ahead. With a **proposed** seven-minute difference, 18:03 falls after it.
The controller may also be wrong. Keep 17:56–18:03 unresolved between these
two readings. It is neither a measured error bound nor evidence of a driver.

The test withholds the alternative for a reset, drifting differences, a
disagreeing or omitted check, a delayed receipt, ambiguous offset, date
alone or too few independent pairs. The method borrows matched points from
[Hootenanny](https://github.com/ngageoint/hootenanny/blob/master/docs/algorithms/RubberSheeting.asciidoc)
and the distinction between offset and drift from
[CISA’s clock check](https://github.com/cisagov/PNT-Integrity/blob/74d5770002e061c85fb88d9f0c14c82797f1714c/pnt_integrity/pnt_integrity/include/pnt_integrity/ClockBiasCheck.hpp).
Run `uv run --locked python -m core.evidence.tests.test_clock_readings` for
the exact line selections, source checksums and separate interpretation.
There is no camera importer or automatic clock correction in this test.

## Recorded chronology and date references

Open **Recorded chronology** to browse the individual timestamps across dates.
Recorded events use communications' `occurred_at` and locations' `observed_at`.
**Acquisition times** uses `collected_at`. **Events and acquisitions** shows
both as separate rows. Open an original to inspect its reported time and source.

Filter by source type, explicit person or vehicle link, and inclusive local dates.
The closed filter summary always names the category, including the default
**Reported events**. When the category is empty, **Show acquisition times**
or **Show reported events** switches categories, keeping the source filters,
local date range and clock display. A collection time alone does not place
the event on that day. **Back to chronology** returns from a cited original
or time claim to the same row and page. Each original can
link a person or a vehicle. Clear one of these filters to switch between them.
Invalid filters show a correction before any results are reported.
**Show UTC times** keeps the filters and page. Results paginate at 25. Equal
readings and overlapping intervals can leave event order unknown.

Open **Source clock details** for the imported row, parser version, interpreted
export timezone and original wording when available. Message delivery, read or
edit clocks and vehicle receipt clocks describe different actions. A supplied
offset can disagree with an export timezone, and receipt can precede a reported
observation. Both readings remain inspectable. Manual records may retain only
the normalized timestamp. A calculated call end uses the reported duration,
including zero. An absent duration leaves the end unknown.

On a cited person or vehicle observation, **Saved journey interpretations**
shows up to three current candidates and links to the full filtered findings.
Each interval runs between cited samples. Its largest sampling gap describes
the period between observations. Open the exact finding for its sources and
method. Other saved interpretations and the underlying observations remain available.

## Unplaced evidence and time claims

Open **Unplaced evidence and time claims** from either timeline view, even on
an empty day. **Originals without a known time of day** lists records by title,
including sources with only a collection or upload time. An imported message
with only a calendar date appears here with the reported day and export timezone.
It cannot place an event or a session at midnight. **Time claims** lists
retained date mentions and source-cited plans, commitments, reported events,
cancellations and corrections. Each list has its own pages. Source type and
reported person can narrow both. Event-date filters apply to dated rows only.

For example, a Tuesday message saying “Tomorrow’s pickup is cancelled” has a
reported message time on Tuesday. The word “Tomorrow” is a relative reference.
A saved cancellation suggestion has its own quotation, source and method
version. Neither places a pickup on Wednesday. Plans and later cancellations
can both appear. An investigator can inspect each one independently.

**Extracted date references** remains a date-only list. Version 2 of
**Extract identifiers and dates** also retains “today”, “yesterday” and
“tomorrow” with their original spelling and exact text offsets. Earlier results
keep their original method and coverage. Any later run follows the normal
processing workflow.

The lists use the latest eligible equivalent result, label partial coverage,
and link to the exact finding and active original. Missing or invalid citations
withhold the interpretation. Timeline browsing requires current case access
and runs locally without initiating processing.

## Review possible event dates

Open **Review possible dates** beside a phrase such as “next Tuesday” in
**Unplaced evidence and time claims** or **Extracted date references**.
The quotation shows nearby words. Open the source title for the original or
**Exact reference** for the saved occurrence and its extraction. Version 5 of
[Extract identifiers and dates](analysis-communications.md#supported-text-operations)
finds “next” followed by a full English weekday in retained Text, messages and
native document text. Older results keep their existing coverage.

The first reading uses the first matching weekday strictly after the reference
day. The other uses the same weekday one week later. Neither reading has
priority. A decoded `.eml` needs one readable Date header with an offset.
Its reference day follows that offset, even if UTC has already crossed midnight.
A message uses its reported time in the displayed timezone. Without either
clock, Pandect leaves the relative date open. An upload, acquisition, date-only
message or date quoted in the email body cannot supply that clock.

**Compare a dated correction** lists statements in other originals, ten at a time.
The local rule looks for “Correction” followed by a colon, comma or hyphen and
a valid YYYY-MM-DD date within 120 characters in the same sentence and on the
same line. Choose a statement about the same event. Its explicit date joins
the alternatives even if the original phrase has no reference clock.
**Use claim alone** removes it from the comparison. The source remains intact.

- A date alone gives day precision. A trailing 24-hour clock such as
  “at 01:30” can give minute precision. Each statement supplies its own clock.
- **Timezone and method** lets you update the readings. Local times use the
  displayed timezone, initially the reader's timezone. A repeated minute shows
  both offsets and UTC times. A skipped minute leaves only the day.
- Owners and editors choose a reading and **Save decision**. Choose another
  reading or **Clear the accepted date** and save again to revise it.
  The decision records the reviewer, time, source versions, quoted ranges,
  timezone, rule version and alternatives. A conflicting save requires review.
  Viewers can inspect the decision and eligible **Earlier decisions**.
- A decision dates the statement's subject. It cannot establish that the
  event happened and never moves an entry on either timeline. Reopening the
  review checks both sources and the exact extraction versions. Archived,
  changed, missing or superseded references withhold dependent readings.
  The review runs locally and sends no material to a model.

[Case transfer](cases.md#transfer-a-case) checks each quoted date against the
saved occurrence, source checksums and extraction version. When the cited text
is in the package, transfer checks the full quotation, including any adjoining
time and quoted email Date header. A correction must retain its own source.
Transfers preserve earlier decisions and archived references without
recalculating dates in the destination timezone.

### Synthetic date checks

The [generated fixtures](../core/evidence/tests/test_date_review.py) check the
following examples. The expected dates and UTC times are fixed independently
of the calculation. These checks cover the stated rules only. They do not
measure accuracy on investigators’ cases or establish that a correction
concerns the same event.

| Fixture | Expected readings |
| --- | --- |
| Email dated 8 June 2026 at 23:45 −0400, “next Tuesday”, then a separate correction | 9, 16 and 17 June, all day precision. Verify the email wording, Date header and correction against their exact offsets. |
| “Next Sunday at 01:30” from 30 October 2026 in America/Toronto | 1 November at both 05:30 and 06:30 UTC, plus 8 November at 06:30 UTC. |
| “Next Sunday at 02:30” from 6 March 2026 in America/Toronto | 8 March at day precision because 02:30 is skipped, plus 15 March at 06:30 UTC. |
| Undated attachment, email with only a quoted Date line, unknown email offset and date-only message | No relative date in all four cases. |
| Invalid correction, unrelated date and 2,001 explicit corrections in one text | Only 1,998 eligible corrections within the first 2,000 extracted occurrences. The review shows partial coverage. |

## Check assignments at an image event

Open a retained [image](original-previews.md#images) and choose **More →
Check assignments**. For example, a depot image shows Van 7 at 18:03. One
roster says Morgan took over at 18:00. The log says Riley handed over at
18:10. Keep both accounts. Neither identifies the driver.

1. An owner or editor selects two active **Text** originals from the case,
   one as the schedule and one as the report. Filter by title or source.
   The first version supports images up to 16 MiB and each text up to
   8,192 characters, 12 nonblank lines and 500 characters per line.
2. Confirm one resource and the event time against the image. Choose vehicle,
   phone number, account, badge or address. Use the source's own identifier.
   An image's collection and upload times cannot establish the event time.
3. Give each clock its signed UTC offset, such as `+00:00` or `-04:00`.
   Use a fixed offset only when it applies throughout that account.
   **Available by (UTC)** optionally limits the review to originals added by
   the end of the selected second and still active, with no later restoration.
   Choose a completed UTC second. Each source shows
   when it entered the case. An earlier effective date cannot backdate intake.
4. Read every line. Confirm its assignee, role, start and end, or mark it as
   a heading or different resource. Mark a line **Unclear** if the reading is
   uncertain. Use `?` for an unknown assignee and `open` only for an explicit
   open end. Keep joint assignments on separate lines.
5. **Compare assignments** previews the scheduled and reported answers.
   Check each quoted line against its highlighted position in the original.
   **Save review** records the readings, reviewer, time, source versions and
   method. Viewers can inspect the history. **How times and coverage work**
   links to the starting day in the reader's Chronology and a local
   [repeated identifiers](analysis.md#repeated-identifiers) search.

Ordinary wording requires a reading for each line. A line with five
pipe-separated fields can prefill the form. If all lines name the same
resource, Pandect suggests it for confirmation. For example, a schedule
could contain the following two lines.

```text
Van 7 | Riley | Driver | 2026-06-12 12:00 | 2026-06-12 18:00
Van 7 | Morgan | Driver | 2026-06-12 18:00 | open
```

### Effective intervals and history

The event spans its stated second, minute or whole date. An explicit end
replaces that default and is exclusive. A timed assignment starts at the
first instant of the stated minute or second and excludes its end. A
date-only assignment boundary can fall anywhere that day. Use `YYYY-MM-DD`
and, when known, a space and `HH:MM` or `HH:MM:SS`.

**Covers** means the assignment applies throughout the event. **Possible**
allows a partial overlap or an uncertain boundary. Pandect keeps both rows
when assignments overlap and withholds a single answer on gaps, uncertainty
or unclear lines. **No covering assignment** describes just the selected
lines. It cannot rule out missing records or other arrangements.

The comparison uses the event date, following the idea of
[dated reference lookups in Stroom](https://gchq.github.io/stroom-docs/docs/user-guide/pipelines/reference-data/#effective-streams).
Each account remains independent. No priority rule picks a winner. The
reading is an investigator assertion. It never changes an original, contact,
vehicle or recorded event and never initiates an external lookup.

A later save for the same image, resource type and exact label replaces the
current review and retains its predecessor. A different spelling starts a
separate history. A new decision must follow its sources and the last
review. If a source or earlier decision is dated in the future, check the
system clock before saving. Recheck the comparison after other edits. A renamed contact
cannot change a recorded assignee. Archiving any source withholds the review.
[Permanent deletion](evidence.md#permanent-deletion) removes dependent
reviews without promoting an older decision.

The preview, save and saved review each use one preview slot for an image
checksum pass with a five-second deadline. If verification is busy, the form
keeps your draft. Compare again before saving.
The limits are 36 checks per account, 72 per case and 144 per installation
per minute. These checks and the text comparisons work offline.

### Manual comparison

The [synthetic controls](../image/tests/test_assignments.py) compare the
answers with hand-read intervals for 12 June 2026. The vehicle uses two
successive driver rows in each account. Changeovers are 18:00 and 18:10 UTC.
The remaining comparisons use the same image time of 18:03 and independent
pairs of records. Each gave the expected assignee or overlap.

| Resource and event | Schedule | Report |
| --- | --- | --- |
| Van 7 at 17:56 | Riley | Riley |
| Van 7 at 18:00 and at 18:03 | Morgan | Riley |
| Van 7 at 18:10 | Morgan | Morgan |
| Reassigned number | Morgan from 18:00 | Morgan from 18:03 |
| Shared login | Riley and Morgan | Riley until 18:10 |
| Temporary badge | Morgan from 18:00 | Morgan from 18:02 |
| Shared address | Riley and Morgan | Riley until 18:10 |

A window from 17:56 through 18:10 with an exclusive end crosses the
scheduled handover. Neither driver covers that whole window in the roster.
A date-only change also leaves two possibilities. These controls test
the interval rule and citation path. They do not measure accuracy on real
rosters or establish who drove, called, signed in or occupied a property.
