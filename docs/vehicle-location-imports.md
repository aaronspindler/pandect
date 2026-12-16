# Vehicle locations and Asset Location CSV imports

Owners/editors add **Vehicle location** evidence or choose **Import vehicle
locations** from Trips, Vehicles, or Add evidence. Viewers inspect sources, reviews,
observations, and private downloads. Every vehicle choice/request is case-scoped;
superusers have no access bypass.

## Import workflow

1. Choose the UTF-8 Asset Location CSV, an optional vehicle, and the export
   timezone. Use the timezone in the export account's [miTrail profile
   preferences](https://info.mitrail.com/en-US/profile-preferences-password-change-740866).
   The form starts at **America/Toronto**. Starting from a vehicle or filtered
   Trips preselects the vehicle. Optionally supply a citation and confirm that
   **Created Time** represents observation time.
2. **Upload CSV** retains the exact file as a Document and queues review
   preparation. Progress updates automatically with JavaScript. **Refresh
   status** works without JavaScript and **Retry updates** resumes paused
   automatic updates. Return from the Document with **Continue vehicle location
   import**.
3. Review original cells and interpreted times. The export timezone governs
   parsing, while the [account or device timezone](cases.md#account-settings)
   governs display. Confirm a vehicle for each Asset/Serial Number pair. The
   upload choice preselects each pair. **Add a vehicle** preserves your review
   choices. Apply the new vehicle to the relevant pairs when you return.
   Paging through the preview also keeps the unfinished mappings and
   duplicate choice. Confirm publication separately after review.
4. Review possible duplicates and confirm **Import locations**. Select **Keep
   the possible duplicates as separate observations** to retain matches. The
   default skips matches. Publication commits all retained observations and
   completion together. Failure retains the CSV without adding observations.

**Review possible duplicates** narrows the preview to flagged rows. Open the
first matching retained observation to check its vehicle. **Inspect earlier row**
opens the original row in the current CSV, even across pages. A matching row
does not establish the same event.
**Back to vehicle** and **Back to vehicles** preserve the originating record or
list filters through review and publication. **Back to Add evidence** restores
the original collection filters and page even after paging through the CSV.

Use **Rows to correct** to inspect invalid rows at their original row numbers.
Upload a corrected CSV to proceed. Reconfirming a completed import returns
its saved result. Retrying identical file, uploader, case, timezone and vehicle
with the same submission ID reopens review without duplicating the file.

Any owner/editor can finish a collaborator's review. Observations attribute the
confirmer separately from the source uploader. Workers recheck edit access and
verified email during preparation/publication. A verified owner/editor can retry
if the original requester loses access or verification. If a different person
retries publication, or a selected vehicle is missing, Pandect reopens the
review. Check the associations and duplicate choices and confirm again. The
publication attempt count carries over when the review reopens.

Use **Back to Trips** from an upload or review opened from Trips to return to
the vehicle and date you were viewing. Completion shows imported and skipped
counts, **View source CSV**, and **Open Trips** when observations were retained.
If all imported observations refer to one vehicle, **Open Trips** opens that
vehicle's history. **Imported observations** is visible immediately and links to
each original with its CSV row, receipt time, asset labels and parser
provenance.

## Review a device association dispute

Open either completed import and look under **Device assignments**. **Compare**
appears when another completed import in this case reports the exact same
Asset and Serial Number but an investigator confirmed a different vehicle.
Both labels must be present. Capitalization, spaces and leading zeros matter.
**Confirmed vehicle assignments** shows the saved choices, including incomplete
labels and assignments whose rows were all skipped as possible duplicates.

Pandect compares ten other imports per page, most recently completed first.
Use **Next imports** to check older imports. Within those ten imports, **Next
disputes** shows another 25 differences. Each comparison links to both source
CSVs, confirmations and current vehicle records. **Inspect CSV rows** opens
the relevant part of the page. Expand a row to read its original cells and
open its observation when retained. Each import shows 25 rows per page.

Matching labels alone cannot identify a device or vehicle. A device can move,
labels can be reused, plates can be copied and a vehicle selection can be
mistaken. Serial Number identifies a reported device label, never a VIN.
The comparison runs locally and uses no plate readings or sightings.

With both CSVs active, owners and editors can accept or reject a link between
the two assignments or choose **Leave unresolved**. **Save decision** adds a
dated, attributed interpretation to **Review history**. Both mappings,
the original checksums and all observations stay unchanged. If a decision or vehicle
detail changes while the form is open, review the updated comparison before
saving again. Viewers can read the history.

Each review references the first retained CSV row of each group and binds
the comparison method (`asset-serial.v1`), source checksums, row fingerprints,
parser versions, timezones, assignments and duplicate choices. Archiving a CSV
keeps that history. Permanent deletion of either CSV includes these reviews in
the deletion inventory. The other CSV and its observations remain. A
[case transfer](cases.md#transfer-a-case) carrying these decisions requires a
destination with device association review support. Transfer checks that each
group has one vehicle UUID in the original lowercase, hyphenated form, even
when every row was skipped. A saved decision requires both vehicles in the
package. Transfer preserves older assignments with no saved decision even
if a previous release allowed the owner to delete the vehicle.

## Supported columns and interpretation

Use exactly these nine headers in any order. Pandect accepts a UTF-8 BOM and
standard CSV quoting, skips blank records, and shows malformed rows that block
publication.

| Column | Interpretation |
| --- | --- |
| Asset | Retained source label; either this or Serial Number must be nonblank. |
| Serial Number | Retained text, including leading zeros; an asset/device identifier, never a VIN. |
| Address | Required reported address, preserved without trimming; no inferred coordinates. |
| Speed | Optional nonnegative `km/h`, at most six integer/three fractional digits. Blank or `-` means unavailable; real zero stays zero. Raw text is retained. |
| Heading | Optional N, NE, E, SE, S, SW, W, or NW. Case/outer spaces are accepted; original retained. |
| Trigger | Retained description; no inferred engine state/activity. |
| Time Summary | Retained text; no inferred duration, start/end time, or presence interval. |
| Created Time | Required timestamp interpreted in the selected export timezone and stored as UTC `observed_at`. |
| Received Time | Optional timestamp interpreted in the selected export timezone and retained as `received_at`, separate from collection and upload times. |

New imports accept both `2026-09-16, 2:57:22 PM` (12-hour) and
`2026-09-16 14:57:22` (24-hour) in either timestamp column.

Every row requires an asset/device identifier and address. Ambiguous autumn and
nonexistent spring times require an unambiguous new export; no offset is chosen
silently. Invalid dates, units/headings, nulls, oversized fields, UTF-8, or CSV
produce recoverable errors.

Identical rows within a file or retained imports in the same case/export timezone
are **possible duplicates**, including archived observations; matches do not prove
the same event/vehicle. By default, retain the first CSV occurrence and skip later
copies; an existing observation causes all matching rows to be skipped. Check
**Keep the possible duplicates as separate observations** to retain all. Import
rechecks under the case lock, so intervening imports/deletions can change skips.
All-skipped imports complete with zero observations; the full CSV/review remains.
Completed-batch retries add no rows.

## Link a miTrail Detailed History export

Use this separate operator workflow to add reported positions to observations
already imported from the nine-column Asset Location CSV. In miTrail, run
**Asset Location - Detailed History** for the relevant devices and dates.
Under **Select columns**, include **Asset**, **Serial Number**, **Address**,
**Speed**, **Heading**, **Trigger**, **Longitude**, **Latitude**, **Created
Time** and **Received Time**. Only **Gps Age** and **Time Summary** are
optional. Download the CSV with each selected header exactly once and use the
displayed report timezone.

The local operator command previews matches and reports aggregate counts.
Supply the case UUID and an active, verified owner or editor's account UUID.

```sh
uv run --locked --env-file .env python manage.py link_mitrail_history \
  --case CASE_UUID --actor USER_UUID --timezone America/Toronto path/to/history.csv
```

Pass all overlapping exports in the same command to detect conflicts between
files. Add `--apply` to retain the original CSVs containing linked rows and
record the matches. Use the runtime that owns the case database and private
media storage. The command accepts up to 32 files, 100,000 rows, 100 devices,
and 100 MiB in total, subject to the installation's file-size limit.

A match requires one active, address-only import observation in the same
case with the same device serial, Created Time, Received Time, address,
speed, heading, and trigger. Both timestamps must resolve unambiguously in
the supplied timezone. Coordinates must be exactly representable at six
decimal places. The command skips missing or invalid coordinates,
conflicting points, unmatched rows, and ambiguous observations. Repeat
deliveries of the same point reuse the existing link. Each link records the
retained CSV row and original observation checksum.

If the case owner has verified a fixed discrepancy between the export and
retained timestamps, use `--observation-time-offset-minutes` with the signed
number of minutes (−1,440 to +1,440) to add to both new CSV timestamps for
comparison. Preview only the affected exports together. Pandect records the
offset on each link. Both originals retain their timestamps and checksums.

The observation's **Info** and the linked trip source show the reported miTrail
position and its CSV source. Trips can plot these coordinates in place of a
geocoded address. Archiving the CSV restores address lookup and review for those
observations.

## Retention and integrity

`geo.VehicleLocationEvidence` extends abstract `geo.LocationContent` with a
required same-case vehicle. Manual records use ordinary location/source fields;
imports also retain batch, logical CSV record number (header is 1), every cell,
normalized speed, and receipt time. These originals are immutable; metadata edits
cannot replace them.

**Download original** returns canonical UTF-8 `pandect.vehicle-location.v1` JSON:
vehicle UUID, location, optional telemetry, row, source document UUID/checksum,
record number, export timezone, and the parser version used. The linked
Document retains exact CSV bytes. Editable metadata/current vehicle details are
outside the checksum. Future parsers must support or reject pending old imports
explicitly, never silently reinterpret them.

New imports use `asset-location.v3`, which accepts both timestamp formats.
Existing v1 and v2 imports keep their original 12-hour timestamp rule. V2 and v3
accept `-` in Speed as unavailable and retain the cell. If an older import rejects
a format now supported by v3, start a new import with the same CSV.

Archiving retains links. Observations, upload choices and reviewed CSV
assignments block individual vehicle deletion, even if all rows were skipped.
Superusers with case access may confirm source-document deletion from Evidence
Details. Its inventory covers CSV, batch, staged/imported rows, dependent analysis,
and files; changed inventories require review again. People/vehicles remain.
Owner-confirmed whole-case deletion is also available. File cleanup follows commit.

`geo` owns `VehicleLocationImport`, `VehicleLocationImportRow`, and
`VehicleLocationEvidence`, their constraints, parser, jobs, and UI. Source files
remain `document.DocumentEvidence`; entities remain `vehicle.Vehicle`.
`geo.vehicle_imports` is the bounded parser. `geo.vehicle_import_jobs` owns
original retention, preparation, publication, and recovery.
`geo.tasks.process_vehicle_import` accepts IDs only. Templates live in
`geo/templates/geo/`; shared deletion uses
`core.evidence.deletion`.

## Operational bounds and scope

Limits are **100,000 data rows**, **100 MiB** (or the application upload limit
if lower) and **100 asset/serial pairs**. Review and results show 50 rows per
page. Addresses allow 20,000 characters, triggers 2,000, other cells 255 and
quoted logical records 64 Ki characters. Each phase has a ten-minute deadline,
60-second statement timeout and 10-second lock timeout. Split files at these
limits.

Preparation and publication use the [background worker](background-tasks.md).
The domain write and delivery record commit together. Publication locks the
case and import, rechecks edit access, integrity, and mappings, and commits the
new rows and completion together.
Repeated delivery and matching confirmation cannot duplicate rows or expose
partial publication. Submitting different vehicle associations or a different
duplicate choice after a confirmation reports a conflict with the saved choices.
Submitting an earlier preparation or retry form after completion confirms the
completed import.

Each phase allows three attempts. Malformed rows need a new CSV. If progress
stops, open **Check interrupted processing** on the import. Pandect checks the
current attempt and retries only if it has lost its claim. An interrupted last
attempt closes as failed. Older attempts may need
[operator review](background-tasks.md#interrupted-imports-and-trips).
Use matching web and worker revisions when
[upgrading](operations.md#upgrades-and-hosted-deployment).

Publication queues applicable checks and refreshes [Trips](maps.md) for
newly retained observations. Trip preparation can queue configured
[private address lookup](maps.md#local-address-lookup) independently.

## Checking published observations

**Processing** shows the import's analysis batch and its individual checks.
Preparation works from published observations and excludes skipped duplicates.
Trips remain independent. See [processing](background-tasks.md#investigator-progress-and-completed-imports).
