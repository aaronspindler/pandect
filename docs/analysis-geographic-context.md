# Geographic context lookup

**Look up geographic context** finds road, venue, building and neighbourhood
candidates around Location, Person location or Vehicle location observations.
New eligible observations queue the configured lookup. To select inputs and
parameters, open **Case overview → Analyze evidence → Look up geographic context**.
**Group nearby observations** uses local coordinates without a reference service.

The [daylight and station study](event-conditions.md) checks two fictional
captions offline. Geographic context lookup does not collect weather.

## From miTrail records to context

The [nine-column Asset Location CSV](vehicle-location-imports.md#supported-columns-and-interpretation)
retains addresses and timestamps. Separate
[Detailed History links](vehicle-location-imports.md#link-a-mitrail-detailed-history-export)
supply GPS positions for trip maps. For a context lookup on an address-only
original, [geocode the address](analysis-locations.md#geocoding-configuration-and-estimate-selection),
choose **Use this estimate** on a candidate, then select that interpretation.
Observations with reported coordinates work directly. Timestamps alone supply
neither location nor reference geometry. No GeoJSON upload is needed.

Choose observations or selected estimates, a grouping distance and search
radius. The method shows whether the lookup is available before the evidence
list. External lookups follow the [case and installation external-services
settings](cases.md#external-ai-and-hosted-search). An operator-controlled
private service configured as local remains available. Requests send coordinate
areas, fixed feature filters, and the reference date. Pandect checks current
access and applicable service settings before requests and publication.

## What a result means

Deterministic anchor-radius groups link each candidate to its supporting member
observation, without assigning one place identity to the cluster. Results retain
reported and estimated positions, observation times, feature IDs, approximate distances,
containment candidates, boundary ambiguity and overlapping alternatives. Building
multipolygons and holes are distinct from roads/point labels. A neighbourhood
point supplies no boundary. Shared buildings prove no occupancy, visit, meeting,
identity or presence.

Open the saved lookup in **Processing** to review nearby features, map labels,
coverage, exclusions and failures. Polygon containment and uncertain boundary
comparisons can appear in **Findings**.

Defaults are **500 m** search radius (1–5,000), **10 m** boundary ambiguity band
(0–100) and **100 m** grouping distance. Queries cover the anchor, farthest member
and search radius. Combined radii above 5,000 m, windows reaching 85° latitude or
crossing the dateline are excluded; narrow the selection/settings to recover.
Small-window local metric approximations and decimal precision do not establish
positional accuracy.

Radius queries can miss large polygons whose boundaries lie outside the query;
OpenStreetMap can be incomplete/outdated. No match does not establish that a feature is absent. Invalid or
unsupported geometry, omitted responses and limits produce counted partial
coverage. Full geometry remains in retained reference JSON.

## Current and historical reference dates

Without a historical timestamp, results describe the retrieved current snapshot.
Dataset, retrieval and observation times remain distinct; current context does
not establish historical conditions.

The historical snapshot field reads whole-second input in UTC regardless of your
account or device timezone. Pandect sends the exact UTC timestamp through
Overpass's date setting. The operator must declare
a history start. Missing history, errors or malformed responses never fall back
to current data or generated-area indexes. Historical snapshots describe map data,
not independently verified real-world conditions.

Each successful response retains exact private bytes/SHA-256, query, selection,
endpoint identity, source/version, attribution, retrieval time, requested date and
supplied dataset timestamp. Results link snapshot and feature IDs to
observations. Reruns preserve responses and the exact estimates used. Viewer
downloads verify current case and source access and the checksum.

For a worked comparison of dated shop labels and aerial coverage, see the
[offline venue study](venue-history.md). It uses synthetic sources and
leaves the original case workflow unchanged.

## Operator configuration

Use identical web/worker settings:

| Variable | Meaning |
| --- | --- |
| `PANDECT_MAP_CONTEXT_URL` | Full Overpass interpreter endpoint, e.g. `https://maps.example.test/api/interpreter`. External destinations require HTTPS. Operator-controlled private services may use HTTP. Empty disables lookup. |
| `PANDECT_MAP_CONTEXT_LOCAL` | Default `false`; set `true` only for an operator-controlled service. |
| `PANDECT_MAP_CONTEXT_NAME` | Required human-readable source name. |
| `PANDECT_MAP_CONTEXT_VERSION` | Required dataset/version identifier. |
| `PANDECT_MAP_CONTEXT_ATTRIBUTION` | Required attribution and licensing notice. |
| `PANDECT_MAP_CONTEXT_USER_AGENT` | Required application/operator identification accepted by the service. |
| `PANDECT_MAP_CONTEXT_HISTORY_START` | Earliest snapshot: UTC `YYYY-MM-DD` or explicitly zoned ISO timestamp. Empty disables historical lookup. |

Requests have a fixed ten-second timeout. Service identification defaults to
`Pandect/0.1`; override it when the operator requires different contact details.

No public endpoint is configured by default. Operators arrange capacity, coverage,
retention and licensing; see public Overpass's
[operating guidance](https://dev.overpass-api.de/overpass-doc/en/preface/commons.html).
Retain attribution and the [OSM licensing notice](https://www.openstreetmap.org/copyright)
with results. This lookup uses neither AI Gateway nor model inference.

## Bounds and validation

Per run: **25 query areas**, **2 MiB/response**, **8 MiB retained responses**,
**2,000 features**, **50,000 returned/assembled vertices**, **1,000 displayed
matches** and **1 MiB finding display bytes**. Exclusions, truncations and omitted
findings are counted. The client follows no redirects and retries nothing
automatically; narrow selections or start a new run to recover.

The isolated parser receives response bytes, coordinates and bounded settings
for geometry assembly and matching. Snapshots and results publish atomically.

Primary references: [Overpass historical queries](https://dev.overpass-api.de/overpass-doc/en/analysis/museum.html)
and [OSM geometry conversion](https://github.com/rapkin/osm2geojson).
