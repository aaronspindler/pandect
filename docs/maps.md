# Trips and the investigation map

Open **Trips** in the case navigation. On smaller screens, open **Menu** first.
This view brings saved possible trips, location coverage gaps, and
the map together for all case roles. Owners and editors can also **Add POI**.
The vehicle and date controls sit above the selected trip. Its summary links to
the first and last observations beside the map, or above it on narrow screens.
The full-width history below compares vehicles, observed places and times,
elapsed time, and source counts. From the first or last observation in
**Overview** or **By day**, **Back to trips** restores the corresponding
trip row and filters. **Selected preview** returns to the current
summary. **Coverage gaps** opens the gap records. Use **View map**, **Trip
history**, or **Points of interest** to jump between sections. Existing Vehicle trips report links redirect here with
supported filters.

When a sighting group links to a current trip, **Back to sighting group**
returns to that proposal. An unavailable trip offers the current map instead.

## Browse trips by day

Choose **By day** to see the most recent date with saved trips for the selected
vehicle or all vehicles. If there are none, the view opens on today. **Show day**,
**Previous day**, and **Next day** use the displayed timezone. Each day includes
whole possible trips that overlap it, so an overnight trip can appear on both
dates. A clock change across midnight can split one local date into two periods.
The map and history date jump include trips from either period. The first and
last observation times include their dates when needed.

If vehicles in the selection have observations awaiting current trip results,
the day shows **Partial coverage** beside the count and links to preparation status.

The list runs from earliest to latest, with up to 12 trips per page. Each trip
has a number and color shared by its list entry and map markers and lines.
The map stays beside the scrolling list, or above it on phones when there is
room. Changing the date, vehicle, page, or visible trips preserves pan and zoom.
Use **Fit selected trips** to bring the currently displayed trips into view. **Only this
trip** isolates overlapping routes. **Show trips on this page** restores the page’s
mapped trips. **Show day** reloads the current selection if case records change.

Lines connect observations in order. Missing positions and flagged estimates
leave gaps. The map labels coverage for each trip. Trips with more than 2,000
observations show their drawable reported endpoints, including verified linked
miTrail GPS coordinates, without a line
between them. **Open trip** shows the full trip map, speed readings, sources,
and address checks. **Back to trips** returns to the originating day and page.
The dated list and its source links also work without JavaScript.

## Person points of interest

**Add POI** links a same-case person to **Home**, **Work**, or **Custom** (for
example Gym). Enter WGS84 latitude/longitude, optionally address/source citation.
Saved notes remain readable. **Add POI here** prefills a clicked/tapped position
before person/label selection. The form works by keyboard, without JavaScript
or tiles. In a case without people, **Add person and return** keeps the
selected coordinates and preselects the newly added person.

POIs are editable investigator assertions, separate from evidence/contact
addresses. Labels verify no residence, employment, ownership, or presence. POIs
require coordinates, never trigger address lookups, and do not enter evidence
analysis. They introduce no external service/inference route.
The [investigation graph](analysis.md#investigation-graph) also lists them
under **Places**. Adding, editing, reassigning or deleting a POI updates
the case activity that the graph checks, including in air-gap mode.

Diamond markers **P1**, **P2**, etc. match **Points of interest**. Popups show
label/person and link to details; identical positions share a marker listing all
POIs. **Show on map** focuses the popup. Escape returns to the control that
opened it. Observation markers use the same keyboard interaction. Polar positions beyond display
limits remain in the list without coordinate changes.

**Search POIs** filters local place records by text, including the person,
label, address and source. **Clear POI search** restores the full list.
The map plots the current page of up to 100 POIs alongside the trip. Person
details list 25 POIs per page and preselect the person when adding.

POI actions preserve the originating map, trip or person and its filters and
pages. Opening a POI from the map or trip's POI list returns to that row.
**Back to trip** falls back to Trips if the selected trip becomes
unavailable. Changing the POI's person keeps the return link to its original
person context.

Owners/editors add/edit/delete; viewers inspect. Requests check current access
and restrict person selection server-side. Stale edits preserve drafts for review.
Deletion needs named confirmation and POST. If the POI changes after you open
the form, review the current person and coordinates and confirm again.
Deleting the linked person or case also removes the POI. Retained evidence
still protects person deletion. POIs record the creator and creation and
update times without versioned history. There is no admin editor.

## Processed vehicle trips

Trips opens with saved possible trips and source links for their first and last
observations. Open a trip to see its map and chronological sources.
Trip findings cite one or more observations in the selected trip. The findings
cover the full trip, even when its observation list spans multiple pages.
Open an original from **Trip observations**, a finding (including a
[sighting group](analysis.md#sighting-groups)), or its first cited source and
use **Back to trip** to return to the row with both page selections preserved.
Opening the first or last observation in the trip summary returns
to that summary. When you open a trip from the daily timeline, Findings,
a single finding or a sighting group, the return link takes you back to
the entry you followed.
Raw Location, Person location, and Vehicle
location observations remain in Evidence rather than the map's main display.
Owners and editors can **Import vehicle locations** from the filter toolbar.
An empty history also offers **Add a vehicle location**.

The **Vehicle** and **Jump to date** controls stay visible above the trip list.
Select a vehicle and use **Show trips** to see its history. Choose a date in the
displayed timezone to jump to the first whole trip that overlaps that day.
The map previews that trip, and the full history for the selected vehicle or all
vehicles stays available in reverse chronological order. When no trip overlaps,
the preview stays clear until you choose **Preview on map** in the history.
**Open trip** takes you to the sources and findings. **Back to trips** restores
the selection and filters. **Clear date** keeps the vehicle selection.

Trip lists and coverage gaps paginate independently at 25 per page. Trip details
show 50 observations per page with evidence and CSV-row links. Processing uses
complete vehicle histories. See [trip rules](analysis-locations.md#automatic-vehicle-trips).

New manual observations, completed imports, archive/restore, and confirmed source
deletion invalidate affected vehicles' trips. A verified owner or editor's write
queues rebuilding. If a superuser with viewer-only case access deletes a source,
an owner or editor must [prepare replacement trips](background-tasks.md#saved-vehicle-trips).
Trips and vehicle details share the current completed generation. When preparation
publishes a trip, the open list and its preview update together. A saved link to
a retained trip whose current generation has changed leads back to Trips.
Cases lacking trips offer **Prepare trips** to owners and editors. JavaScript
submits this idempotent POST automatically for eligible users and shows when the
request is pending. If the request cannot be confirmed, **Prepare trips** is
available to retry. Follow the link to **Processing** for the last progress
time and recovery. **Check and retry** leaves a live attempt running. See
[interrupted imports and trips](background-tasks.md#interrupted-imports-and-trips)
for older jobs and final attempts.
GET never enqueues work.

The summary links to the first and last observations in the saved trip. Map
markers **A** and **B** identify the first and last mappable observations.
These can fall inside the trip when endpoint positions are missing or flagged.
Lines connect reported positions or usable address estimates in time order.
An isolated reported position or estimate has its own marker with source links.
Flagged address pins are visible and leave breaks in the line, as do missing
positions. The initial map extent fits the selected trip if it has drawable
positions. **Fit trip** returns to that extent and **Fit trip and places on this page** includes POIs on
the current page. Arrows follow observation order. Color and line pattern show the speed reported at the next
observation. The key distinguishes under 30, 30 to under 60, 60 km/h or more, and
unavailable speed. The bands represent point-in-time readings. Speed between
observations remains unknown. **Trip observations** displays seconds in
timestamps and lists exact reported speeds, including zero. Concise context and
tile-provider privacy details stay visible beside the map. **Map details**
retains interpretation, lookup, and keyboard help.
When there is no background tile service, the map and day view show an
approximate metric scale at the center latitude. The scale updates as you
pan or zoom, without contacting a map provider.
Trips without drawable positions remain listed.
First/last observed places/times verify no departure/arrival, continuous presence,
driver, or travelled distance. Positions beyond Web Mercator ±85.05112878° remain
inspectable without clamping originals.

Geometry streams in pages of up to 500 sources. Requests recheck current case
access and trip generation. The map can reuse complete reported-coordinate data
after rechecking its revision. Address estimates are read fresh. The map shows
when a route is loading and offers a page reload if a geometry request fails or
times out. Trip and source lists work without JavaScript or tiles.

## Local address lookup

Trips use [linked miTrail GPS coordinates](vehicle-location-imports.md#link-a-mitrail-detailed-history-export)
as reported positions. The source list links to the retained Detailed History
CSV and row. Linked positions take precedence over address estimates.

Address-only trips process without geocoding. The trip map names pending or
failed address preparation and links to Processing. After publication, the worker
can queue missing private-geocoder lookups in batches of 25 distinct addresses.
Batches continue across eligible trip history. Preparation identifies saved
lookups by observation and checksum, and queues assessments from their results.
Failed lookups can be retried in Processing while trip summaries remain available.
Addresses over the lookup limit stay readable in the original and are labeled as
unsupported for lookup.

When a saved trip still needs address checks, an owner or editor can open it
to start the background work. Pandect reuses compatible retained lookups. Older
candidates whose retained address is insufficient for a clear comparison can
get a new private lookup using the original address.
After the operator rebuilds the National Address Register index, open **Trips**
with all vehicles selected to start checking eligible saved addresses across
the case again. Use **Prepare trips** if automatic preparation is unavailable.
If a saved lookup still awaits a check after preparation finishes, choose
**Check saved addresses again** on the trip to queue the checks for that vehicle.

Configure the private geocoder on web and worker. The worker first sends the
original address. The optional local National Address Register can corroborate a
Canadian mailing postal code and use a unique building point for an inconclusive
or failed lookup. See [register setup and comparison rules](analysis-locations.md#optional-local-national-address-register).

A clear address match plots as an estimate without a confirmation step. Reported
coordinates take precedence, followed by an investigator's explicit choice for
that source. The observation list links to the original evidence and the address
check, including the register point and its source when used. If the result is
inconclusive, the map shows a flagged estimate where one plausible point exists.
Otherwise it shows a gap. Open **Processing → Needs review → Trip addresses**
and choose **Review address**. **Mark reviewed** clears the
Processing item and preserves the map state and review history. Enter from a trip
to return to its filters and exact observation. The estimate choice shows the
current address conflict when one was retained. A changed result
can need review again. Selecting or clearing an estimate refreshes geometry and
preserves original observations and trip segmentation.
When the operator switches back to a previous register release, Pandect reuses
its matching retained check if available, including any saved review.

### Reading the address match

In **Trip address check**, compare **Register address match** with
**Register position**. A confirmed unit can share a building or access
point with other units. If the report omits the unit, a shared location can
still support an estimate. It cannot establish which unit was involved.
An unknown unit stays in the original address. Open the original geocoder
result to see its alternatives. Earlier checks show only the details they saved.

For “Oak Street between Elm and Pine”, a street point alone leaves a gap.
Keep the report with its source. The [local road study](address-precision.md)
shows what additional reference data could establish.

## Observation maps in findings

**Selected observation positions** loads configured background tiles when
external services are available for the case. Circles show reported positions,
squares show selected address estimates, and diamonds show lookup candidates.
Markers link to the source observation or retained estimate. The background
shows geographic context for orientation. Candidate status and retained
coordinates still govern interpretation.

**Coordinates and sources** works without JavaScript or tiles and includes
positions outside Web Mercator's latitude range. Interactive markers remain
available with background tiles off. If the interactive map
cannot start, distinct coordinates also appear in a north-up relative position
plot with one approximate local distance scale.

## External tiles and privacy

The locally served [Leaflet build](../geo/static/geo/vendor/leaflet/README.md)
renders maps. Opening Trips or an observation map uses the configured tile
provider when [external services](cases.md#external-ai-and-hosted-search) are
available. The map names the configured tile host, which receives the
browser IP, site origin and viewed tile areas. In area comparisons, opening
the optional picker starts these requests. Marker details and evidence render within Pandect. Tile images use
origin-only referrers and follow the provider's cache headers.

Pandect checks current case access, the external-services switch, and the
configured destination on each tile redirect. Disabling external services stops
new redirects from open pages. Tiles the browser already loaded can remain
visible until reload. Reload an open map after enabling external services or
changing the provider. Trip paths, POIs, and source links remain available with
tiles off.

Basemaps provide orientation. Use [Geographic context](analysis-geographic-context.md)
for explicit lookups with retained responses and provenance.

Keyboard users pan with arrows, zoom with +/− or 44px controls, inspect markers,
and use lists/source links. Wheel zoom is disabled for document scrolling; touch
uses Leaflet pan/pinch behavior. Lists stay outside map gestures. Tile failures
explain retry and leave paths, POIs, and lists usable.

## Operator configuration

| Variable | Default and behavior |
| --- | --- |
| `PANDECT_MAP_TILE_URL` | Empty disables background tiles. OpenStreetMap: `https://tile.openstreetmap.org/{z}/{x}/{y}.png`. Use an HTTPS raster template with `{z}`, `{x}`, `{y}` and no credentials, query, or fragment. The browser receives the tile destination when external services are available. |
| `PANDECT_MAP_TILE_ATTRIBUTION` | Optional plain-text provider attribution; OpenStreetMap copyright remains visible. |

Compose passes both to the shared application environment. Hosted/high-volume use
needs a suitable provider or private tile service. [OSMF policy](https://operations.osmfoundation.org/policies/tiles/)
requires attribution/valid browser referrer, prohibits bulk/offline downloads, and
offers no availability guarantee. Pandect requests viewed tiles only, without
prefetch, bulk download, retry loops, or cache-busting. Browser tests mock tiles.

## Validation

Use the [disposable PostgreSQL setup](validation.md#local-checks) and
[install Chromium](validation.md#browser-checks) before running these checks.

```sh
uv run --locked --env-file .env python manage.py test --settings=config.tests.settings geo.tests.test_map geo.tests.test_map_geocoding geo.tests.test_pois config.tests.test_product_access --noinput
uv run --locked --env-file .env python manage.py test --settings=config.tests.settings geo.tests.map_browser --noinput
```

The browser journeys use synthetic trips and POIs with mocked tiles. Cover
keyboard controls, reflow, unavailable tiles, estimate selection, source
navigation, the case external-services switch, and the no-JavaScript list.
Keep captures under ignored
`data/validation/maps/`.
