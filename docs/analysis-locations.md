# Location analysis methods

Retained runs compare up to 500 same-case observations and preserve original
values, row provenance, checksums and parameters. Counts, grouping and movement
use one interpretation per original. Quality review can show alternatives and
counts each original once. Plain Locations remain unassigned.

Spatial methods use reported coordinates or selected estimates. Address-only
rows need an estimate for coordinate comparisons. [Automatic trips](#automatic-vehicle-trips)
can also use addresses. Derived coordinates stay separate from reported
coordinates, and comparisons can flag disagreements.

## Available comparisons

| Method in Analyze evidence | Result and interpretation |
| --- | --- |
| Compare recorded addresses | Compares original wording, normalized spacing and Unicode, leading street numbers and explicit units. Some street suffixes have recognized aliases. Units and unrecognized formats stay distinct. A shared street name alone cannot establish a location. |
| Review observation quality | Checks event, receipt, collection and upload times, export timezones, missing times or positions, possible repeats and receipts dated before events. See **Processing** for event order by import and subject. |
| Group nearby observations | Groups original observations within a radius of an anchor without consulting roads or buildings. Proximity alone cannot establish a visit, meeting or occupancy. |
| Find observations in an area | Checks positions against a circle or polygon. Shows possible matches inside and outside the boundary, flags ambiguity and counts observations excluded for missing coordinates. |
| Inspect candidate visits and frequent places | Groups consecutive nearby samples by subject. A visit requires a minimum observed span. Large gaps split visits. Reports include counts, first and last times, UTC start patterns and each excluded gap’s endpoints and duration. Frequent places receive no home or work label. |
| Inspect candidate journeys and drives | Uses timed observations, stops and maximum gaps for each subject. Keeps every included sample, endpoints, largest sampling interval, elapsed time and each excluded gap’s bounds. Distance sums straight segments and cannot establish a road route. |
| Compare recurring movement patterns | Counts directed endpoint pairs, samples, durations, UTC departures and monthly coverage. Two-period comparisons include denominators, shares and possible shared corridors between endpoints. Reverse trips stay separate. Check for missing periods and changes in reporting density. |
| Compare possible co-location | Lists pairs of observations linked to different people or vehicles within the chosen time and distance tolerances. Point samples alone cannot establish overlapping stays, a meeting or a relationship. |
| Review unusual location transitions | Flags adjacent observations of the same subject with distant positions at the same time, rapid changes or gaps. Check the source data before drawing conclusions about travel. The method infers neither transport mode nor deception. |
| Compare reported location conflicts | Compares at least two observations with the investigator’s description of an event or place. Check the claimed associations and differences in time and distance. Similar timestamps alone establish no contradiction. |

Decimal precision gives no measure of location accuracy. Address estimates may
cover broad areas. Consider uncertainty when judging proximity and boundaries.
Offline grouping uses coordinates alone. A separate
[geographic lookup](analysis-geographic-context.md) retains attributed, dated
references and coverage limits.

The sort-order summary covers selected timed originals. Newest-first and
oldest-first order are ordinary export formats. For mixed order, inspect the
cited rows in Processing. Address transformations and coordinate coverage also
stay with the saved run. Findings retain actual time and position flags and
candidate matches between observations.

For **Find observations in an area**, enter the centre and radius or supply
boundary coordinates. **Choose an area on a map** previews the same fields.
Click a point or pan with the arrow keys and choose **Use map centre**. Change
the map action to add boundary points. A boundary takes precedence over a
radius. The [map provider](maps.md#external-tiles-and-privacy) receives tile
requests only when you open the picker and external services are available.

## Compare plans with locations

Open **Case overview → Analyze evidence → Compare plans with locations**.
Starting from an eligible evidence record checks that exact source on the
first visit. You can clear the checkbox or choose different sources. Select
at least one quoted passage from a message, captured text, supplied transcript
or exact retained extraction, OCR or transcription. A saved claim suggestion
can supply the quote with its AI attribution. Select at least one observation,
or include the samples from a retained visit, journey or active vehicle trip.
The picker shows saved trip observation counts. If a saved trip, journey or
visit would use all available source slots before adding the required statement,
the picker links back to individual observations. This method runs locally.

Select the exact occurrence, subject, place and any interpretable time. Supply
its UTC offset or explicitly choose the displayed timezone for times lacking an
offset. A repeated or missing local hour requires checking the source. Leave
the time unresolved if the offset is uncertain. Cite the reference for a
relative time. Use one interpretation for people or vehicles named together.
Add separate interpretations for ambiguous subjects, places or times.
The reported sender and recipient stay separate from the claim subjects.

The result cites supporting and contrary samples for each subject and discloses
gaps and unresolved readings. A conflicting sample can raise a discrepancy
for a claimed instant. A matching record supports the comparison while leaving
attendance, driver identity and continuity unresolved.

**Edit interpretation** changes the reading of the same exact quotation and
flags linked cancellations and corrections. Review the updated statements
before queuing. To use different words, add a separate interpretation.

**Restart source selection** restores available selections, searches and pages.
**Cancel** and result return links reopen the starting record and filters while
the record is available. Open a passage for highlighted wording and page, line
or recording anchors. **Browse related exchanges** opens existing cross-channel
findings for a cited message or call.

The run keeps the trip generation and ordered members. Changed inputs or revoked
access withhold dependent material. Each comparison allows up to 500 source
snapshots, 1,000 interpretation–observation pairs, 32 KiB settings, 4 MiB results
and 16 MiB loaded material by default. Narrow oversized selections.

## Parameters and bounds

| Parameter | Investigator form default | Supported range |
| --- | --- | --- |
| Nearby/stop distance | 100 m | 1–100,000 m |
| Coordinate discrepancy threshold (location quality and equal-time travel checks) | 100 m | 1–100,000 m |
| Maximum gap for movement segmentation | 60 min | 1–10,080 min |
| Minimum observed span for candidate visits | 5 min | 0–1,440 min; at least two samples still required |
| Co-location time tolerance | 10 min | 0–1,440 min |
| Rapid-transition screening threshold | 300 km/h | 1–3,000 km/h |
| Proximity query radius | 100 m | 1–500,000 m |
| Near-boundary ambiguity band | 10 m | 0–10,000 m |

Forms expose only relevant assumptions. Quality review compares reported and estimated
coordinates against the discrepancy threshold; travel checks use it for equal-time
positions. Same-event comparison has no time/distance tolerance.

Clearing the radius uses the processor's 1,000 m default.

Distances use a spherical Earth approximation, including poles/dateline. Polygon
classification uses latitude/longitude ray crossing and locally projected boundary
distances. Polygons require 3–100 vertices; self-intersections/degeneracy are
rejected. Split dateline-crossing polygons into queries. Broad polygons need care;
this is no surveying tool. Radius queries avoid the polygon limitation.

Groups use first-member anchors, without transitive proximity chains. Identical
originals/parameters give identical groups. Visit first/last samples establish
neither continuous presence nor actual arrival/departure. Gaps can reflect missing
reporting. Co-location compares timed positions for different people or
vehicles. The report counts eligible pairs before applying the selected
time and distance limits, and reports how many were compared if the 1,000
candidate cap stops the check. Travel checks count adjacent timed positions for
the same person or vehicle and distinguish transitions within the gap limit.
Without an eligible pair, either check reports insufficient evidence. A
completed check can have zero matches.

## Comparing movement across periods

Fill all four movement-period fields in UTC. The form uses UTC independently of
your account or device timezone. Saved parameters use ISO timestamps:
`period_a_start`, `period_a_end`, `period_b_start`, `period_b_end`, e.g.
`2026-10-01T00:00:00+00:00`. Times normalize to UTC; windows include starts and
exclude ends. Ends must follow starts, without overlap. Incomplete, naive, reversed
or overlapping windows are rejected. Separate segmentation can truncate journeys
at period boundaries.

Per subject/window, results retain duration, timed observations, usable/missing
positions, first/last usable observations, observed span, largest sampling interval
and excluded-gap count. Summed intervals below the gap threshold measure sampling,
not continuous observation/presence. Unknown times remain unassigned. Empty periods
show zero denominators, unknown interval measures and overall selection links.

Directed pairs retain journey counts/shares, UTC departure distributions and
observed durations. New/absent pairs or changed shares describe selections, not
suspicious behavior. Missing journey coverage produces insufficient comparison,
not asserted behavior change. Without periods, monthly counts retain full-month
denominators and selected coverage.

When each period has journeys containing a distinct interior spatial group,
ordered group sequences expose shared/new sequences, anchors and source links.
Endpoints alone cannot establish corridors; reporting density can change sequences
along the same actual route. No road-network path is reconstructed.

## Trial of nearby movement in two vehicle histories

Keep [#384](https://github.com/aaronspindler/pandect/issues/384) in
[offline tests](../geo/tests/test_movement_intervals.py). Grouping helped
separate repeated movement from a stop or a single crossing. It also reported
movement for two stationary receivers with the same position error. Defer
an investigator-facing interval until source accuracy and clock quality can
be checked on representative histories. **Compare possible co-location**
still reports point pairs.

### What qualified

`shared-motion.v1` starts with the existing point list for two selected
vehicles in one case, from 14:00 inclusive to 16:00 UTC exclusive on
16 September 2026. The trial uses at most 500 observations, a 100 m radius
and a 60-second clock tolerance. A partial comparison yields no intervals.
Each pair cites both originals, their observation times, positions and
origins, time difference and separation. The trial supplies a separate
5 m radial error bound per reading unless stated otherwise. Pandect has
no measured accuracy field. Missing bounds and estimated positions cannot
qualify. Adding both bounds to the separation must keep it within 100 m.

Count equal readings at one instant once while retaining every source.
Require a unique counterpart by time in both directions. A competing
observation matters even if it is too far away to appear in the point list.
Split at an intervening sample, a reported collection break or more than
six minutes between observations on either side. Never interpolate a position.

Group at least three consecutive pairs. For each step, require at least
150 m of displacement on **both** vehicles after subtracting the two error
bounds on each track. Record **Little change** separately when both steps
are at most 50 m after adding those bounds. Other steps break the interval.
Keep each vehicle's distinct count and elapsed span separately. The rule
describes sampled positions. It cannot identify a driver or establish a
meeting, a shared route or coordination.

### What changed on review

- Four observations five minutes apart produced four pairs, each 11.12 m
  apart, for both parallel travel and stationary proximity. The rule separated
  15 minutes of movement from 15 minutes of little change. One crossing
  produced a single pair. A shared stop separated two movement intervals.
- In the [export cutoff example](https://github.com/aaronspindler/pandect/issues/396),
  rows 2–4 in both histories cover 14:00–14:10. Rows 5–7 resume at 15:10
  in the next export. The second example includes S8 row 5 at 14:30
  while S7 has no interior row. S8 resumes matching at row 6. Both examples
  leave the hour between matches unsupported and retain the separate
  explanations. A common cutoff cannot show that the vehicles stopped,
  separated or travelled together.
- A two-vehicle comparison with 1,024 eligible pairs stopped at the
  1,000-pair cap. The trial withheld all intervals. In a separate test with
  250 observations per vehicle at 28-second spacing, all 62,500 comparisons
  finished. Multiple time matches made the result inconclusive.

The 20 labelled examples contained 19 movement intervals. A match required
both original endpoints on both vehicles. A missed split can produce one
false interval and two misses. The first two rows simulate a reviewer
grouping three or more time-ordered pairs from the existing list, using
the same six-minute limit.

| Method | Intervals found | False intervals | Missed |
| --- | ---: | ---: | ---: |
| Nearby pairs with advancing times | 12 | 6 | 7 |
| Also check for 150 m of displacement on each side | 13 | 4 | 6 |
| Check the full selected histories, coverage and error bounds | 16 | 1 | 3 |

The three misses involved a 61-second offset, slow movement and absent
accuracy information. Two stationary receivers alternating between their
reported position and a point about 334 m away produced the false interval
with 5 m bounds. Allowing 350 m of uncertainty withheld it.

Across 100 replays per example, median local processing took 180 µs for
the point list and 260 µs including grouping. Scripted review took another
23 µs to check displacement on listed pairs or 1.5 µs to read the grouped
endpoints. These measurements exclude storage and rendering. Human review
time and field accuracy remain unknown.

Run the qualification tests in the [disposable environment](validation.md#local-checks).

```sh
uv run --locked --env-file .env python manage.py test --settings=config.tests.settings geo.tests.test_movement_intervals
```

## Geocoding configuration and estimate selection

In **Analyze evidence**, choose **Look up geographic coordinates or addresses**
to search by address or reverse-geocode a point. For roads, buildings and
venues near a point, use [geographic context](analysis-geographic-context.md).

Use an operator-configured Nominatim-compatible service. No public default exists;
`nominatim.openstreetmap.org` is rejected for batch processing. Operators arrange
capacity/datasets/licensing. The public [usage policy](https://operations.osmfoundation.org/policies/nominatim/)
restricts traffic and requires identification, caching and attribution; Pandect
does not offer that service as a generic backend.

| Name | Meaning |
| --- | --- |
| `PANDECT_GEOCODER_URL` | Nominatim-compatible base endpoint. External destinations require HTTPS. Operator-controlled private services may use HTTP. Empty disables lookup. |
| `PANDECT_GEOCODER_LOCAL` | Default `false`; set `true` only for operator control, never inferred from a private hostname. |
| `PANDECT_GEOCODER_NAME` | Human-readable source. |
| `PANDECT_GEOCODER_VERSION` | Dataset/version identifier. |
| `PANDECT_GEOCODER_ATTRIBUTION` | Required attribution/license notice. |
| `PANDECT_GEOCODER_USER_AGENT` | Application/operator identification accepted by the service. |

Requests have a fixed ten-second timeout. Service identification defaults to
`Pandect/0.1`; override it when the operator requires different contact details.

Processing requires current edit access. External services follow the
[case and installation settings](cases.md#external-ai-and-hosted-search).
An operator-controlled geocoder explicitly configured as local remains available
with external services off. Pandect rechecks access and applicable service
settings before requests and publication.
Only selected addresses/coordinate queries are sent, without case/person/vehicle
identifiers or evidence records. Sent requests cannot be recalled.

Runs allow 25 distinct queries, sharing identical queries only within that case/run.
Responses allow five matches and 256 KiB. Lookup addresses above 2,000 characters
are unsupported; originals can be longer. Requests reject redirects. An
inconclusive private lookup can qualify for the local register check below.

For imported comma-delimited Canadian addresses containing street, municipality,
province, `CAN` and trailing Canadian-format postcode, forward lookup sends
`CAN` as `countrycodes=ca`, preserving other fields/postcode. Other formats pass
unchanged. Saved lookup results retain submitted queries. Adjustments retain the
original address, country filter and explanation even on failure or no match.
Each distinct original gets one request, without street/city-only broadening.
Returned addresses can still disagree, including postal codes.

[Forward lookup](https://nominatim.org/release-docs/latest/api/Search/) retains
coordinates, the display address, structured address fields, granularity,
the bounding box, source reference,
attribution, lookup time, query and version, keeping alternatives distinct.
[Reverse lookup](https://nominatim.org/release-docs/latest/api/Reverse/) returns
a nearby indexed object that may disagree with the actual point's address.
Neither establishes measured accuracy.

Open the saved geocoding run in **Processing** to compare alternatives grouped
by lookup. For spatial use, open a candidate and choose **Use this estimate**.
Choose **Stop using this estimate** to clear it. The lookup retains these review
decisions. A saved spatial analysis links to the exact estimate it used, even
after that estimate is cleared. No-match, unsupported, quota/authentication,
invalid-response and unavailable-service outcomes stay distinct. Partly failed
batches retain candidates with partial coverage. No eligible address/coordinate
means insufficient evidence and no service request.

Case search includes the candidate address, coordinates, granularity, source,
dataset version and attribution from eligible saved estimates. Open the result
for the full licence and original lookup. The search result shows the current
selection and marks accuracy as unknown. Changing that selection leaves the
saved candidate intact. A saved Chat citation keeps the same candidate and
flags a change in selection. Only currently selected estimates are available
as coordinate inputs to analysis. Ordinary Findings omits these lookup details.

The [trip map](maps.md#local-address-lookup) prepares private lookups for saved
trip sources and plots clear matches as estimates. Reported coordinates and
explicit investigator choices take priority. Flagged estimates appear on the
map and leave a break in the trip line. Use the observation's address details
to see the source and the lookup. Saved spatial analyses still require explicit
selection and original evidence stays intact.

### Optional local National Address Register

The [Statistics Canada National Address Register](https://www150.statcan.gc.ca/n1/pub/46-26-0002/462600022022001-eng.htm)
can corroborate Canadian mailing postal codes and supply address points. Pandect
uses a local copy of a dated release with coverage determined by the imported
provinces and territories. It compares the civic address independently of the
reported code, including street direction, a supplied unit, and the complete
civic and mailing address variants.

After an inconclusive or failed private forward lookup, a matching civic address
with one usable register building point can supply the trip's address estimate.
This covers no matches, mismatched addresses or postal codes, imprecise matches,
and competing geocoder candidates. The proposed point stays flagged if all
precise, exact civic geocoder candidates are more than 50 m away. A reported
postal code that differs from the register also keeps the point flagged unless
a precise geocoder candidate within 50 m supports the register's postal code.
If the register supplies a point without a postal code, a conflicting reported
and geocoder code still needs review. Ambiguity about which building matches the
reported address remains unresolved.

A supplied unit must match exactly after normalization. Omitting it can
produce a building estimate only when all matching rows share a location.
With no unit supplied, a postal match needs one explicitly unitless record.
New checks save
the compared unit with the register details so the
[review](maps.md#reading-the-address-match) can distinguish those outcomes
without consulting a replacement index.

The building point can represent a driveway or road access. The check retains
the original lookup, register release and records, and register coordinates. If
geocoder results match the civic address, it shows the distance to the
candidate used to resolve or flag a postal conflict, or to the nearest precise
match otherwise. If only imprecise matches exist, it shows the nearest one.
A register point provides address context as of the release date. Travel,
occupancy, and identity require separate evidence.

Without a usable register point, Pandect keeps the postal checks. If the source
and candidate codes differ, the register must support the candidate's code for
the geocoder estimate to connect the trip. A completed no-match and a unique
register mailing code can trigger one bounded private lookup using the corrected
query. An eligible register point avoids that extra request. Prior assessments
and their review history stay available when a rebuilt index produces a revised
assessment.

Before enabling the register, verify that its regional coverage and [licence](https://www.statcan.gc.ca/en/terms-conditions/open-licence)
fit the intended address corroboration. The licence prohibits linking data for
the purpose of attempting to identify a person, business, or organization.
Follow the notice requirements in the [release guide](https://www150.statcan.gc.ca/n1/pub/46-26-0002/462600022026001-eng.htm)
and the [Yukon licence](https://yukon.ca/en/your-government/open-government/open-government-licence-yukon)
where applicable.

Download the chosen release from Statistics Canada. For Canada-wide coverage,
extract all `Addresses/Address_*.csv` and `Locations/Location_*.csv` files from
the same release. To limit coverage, use the files for the same set of provinces
and territories from both folders. The following example builds the national
June 2026 index in the ignored `data/` directory.

```sh
mkdir -p data/nar/2026-06-26 data/reference
unzip -j /path/to/202606.zip 'Addresses/Address_*.csv' 'Locations/Location_*.csv' \
  -d data/nar/2026-06-26
uv run --locked --env-file .env python manage.py build_address_register \
  data/nar/2026-06-26/Address_*.csv \
  --locations data/nar/2026-06-26/Location_*.csv \
  --release 2026-06-26 --output data/reference/address-register.sqlite3
chmod a+r data/reference/address-register.sqlite3
```

Use the publication date of the files supplied to the command. Existing
postal-only indexes remain readable. The `--locations` option adds building
points to a new index. The national archive and extracted CSVs require several
gigabytes of disk space, plus space for the SQLite index while it builds. The
command builds the read-only SQLite artifact separately from PostgreSQL and
installs it after the build completes. Rebuild it when changing the release or
coverage.

Set `PANDECT_ADDRESS_REGISTER_PATH` to the absolute index path in the web and
worker environments. An empty setting disables the register checks. Give
the application's service user read access to the index after each build. In
containers, place the file in a separate read-only directory shared by web and
worker so evidence backups can remain independent of this rebuildable public
reference. For self-hosted
Compose, add the following to a `compose.address-register.yaml` override and
set `PANDECT_ADDRESS_REGISTER_PATH=/app/reference/address-register.sqlite3`:

```yaml
services:
  web:
    volumes:
      - ./data/reference:/app/reference:ro
  worker:
    volumes:
      - ./data/reference:/app/reference:ro
```

Start Compose with `docker compose -f compose.yaml -f compose.address-register.yaml up -d --wait`.
For native hosted services, mount the directory read-only at the same location
in web and worker. For the host development server and worker, set the absolute
path on the host. Both processes must see the same index release.
After rebuilding the index, open **Trips** with all vehicles selected as a case
owner or editor to start reassessment of eligible saved addresses in that case.
A new address assessment configuration starts a fresh pass even if address
preparation failed under the previous configuration. The pass reuses eligible
saved lookups and keeps its own three-attempt limit.
Use **Prepare trips** if automatic preparation is unavailable. The
[trip map](maps.md#local-address-lookup) also offers a targeted recheck when a
saved result still awaits a check.

## Automatic vehicle trips

Trips and vehicle details share saved possible trips. New observations,
completed CSV imports and archive/restore queue vehicle rebuilding. Existing cases
use idempotent **Prepare trips** POSTs. Owners and editors can trigger preparation
by opening Trips with JavaScript enabled or by submitting the form. Viewers can
inspect results. Processing shows progress, generations, failures, and recovery.

Workers read up to 500 active observations per chunk across the full vehicle
history. Each chunk verifies access and the source revision. Only a complete,
current generation publishes. Published trips stay with their original
generation. Changes can supersede an active rebuild. The
current generation and any generation cited by a saved or queued analysis or
Evidence chat retain their input snapshots. Cleanup retires uncited derived rows
in bounded steps and keeps generation history. Confirm the previous worker
stopped before recovery. Each recovery phase allows up to three attempts.

Vehicle pages show up to five recent trips. Trips shows 25 trips per page and
jumps to the first whole trip overlapping a selected day. Times use the account
or device timezone, falling back to UTC. Trip processing uses active observations
across the complete vehicle history. See [Trips and the investigation map](maps.md).
The Trips page uses one database snapshot for source validation, trip and gap
pages, and preparation status.
Trip detail leads with the first and last recorded observations and the elapsed
span. The source list exposes every observation and imported row provenance.
An evidence reader links back when its exact active observation belongs to one
current possible trip.

Vehicles segment independently using same-case observations and consistent import/
document relationships. Untimed rows remain in coverage but cannot form trips.
Coordinates take precedence when both exist; positions within 100 metres are
nearby. Otherwise conservative address normalization compares places without
inferring coordinates. Stationary groups split trips after five observed minutes
with no positive speed anywhere. Gaps above one hour, conflicting equal-time
positions and incomparable positions also split sequences. Stationary-only
observations form no trip.

Address-only CSV trips can be built from original addresses. After publication,
the configured private geocoder prepares estimates. Maps connect reported
positions, clear address estimates, and individual estimates selected by an
investigator. The map retains attribution and shows breaks for unresolved or
flagged positions. See [map lookup](maps.md#local-address-lookup).

First and last recorded places and times bound the observed span. Actual
departure, arrival, route, travelled distance, driver and continuous presence
remain unknown.

### Saved trips in Evidence chat

For a vehicle name, plate or VIN, chat can read up to three recent published
possible trips. It can also open the trip containing a shortlisted observation
or compare a timed message with trips recorded within one hour of its timestamp.
Date-only messages supply no time of day. A comparison can follow the first and
last observations to nearby timed messages. The one-hour search window identifies
candidates for reading. Timing alone does not establish a relationship.

Each chat trip reference links to **Saved possible trip** with the times, places
and supporting observations from that specific generation. Chat can verify up
to 64 observations per trip; the Trips workspace provides longer histories.
A rebuild preserves cited generations. Archiving a contributing observation or
its source export withholds the dependent reply. Confirmed permanent deletion
includes replies and later conversation turns that depend on the retired
generation.
