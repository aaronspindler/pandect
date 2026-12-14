# Can a saved trip distinguish two roads?

**No-go for road estimates** ([#122](https://github.com/aaronspindler/pandect/issues/122),
[#61](https://github.com/aaronspindler/pandect/issues/61)). Both roads fit the
same endpoints. A third sample matched only the southern road but also fit
an off-road detour. Actual travel, distance and moving time remain unknown.
Use [Trips → Open trip](maps.md#processed-vehicle-trips) to check the sources.

## One saved trip

The synthetic southern trip recorded A, (60, −2) and B at 0, 90 and 180 s
after noon UTC on 1 October 2026. Endpoint displacement was 1,334.34 m.
[Find candidate journeys](analysis-locations.md#available-comparisons) summed
the two straight segments to 1,335.08 m. Using just A and B gives two road
scenarios.

| Hypothetical path | Road length | At 36 km/h | At 54 km/h |
| --- | ---: | ---: | ---: |
| North | 1,338.75 m | 133.9 s | 89.2 s |
| South | 1,495.42 m | 149.5 s | 99.7 s |

Both paths fit within 180 s at either assumed constant speed with no delays.
The observations contained no speeds.

## Reproduce the comparison

In the generated offline graph v1, valid on the trip date, (x, y) gives
longitude and latitude in 0.0001° units. Follow arrows only. A = (0, 0) and
B = (120, 0). Sum [spherical edge lengths](../geo/coordinates.py) and divide
by 10 or 15 m/s.

- North runs A → (10, 2) → (110, 2) → B.
- South runs A → (10, −12) → (40, −2) → (80, −2) → (110, −12) → B.
- A disconnected edge runs (130, 20) → (140, 20).

The [PostgreSQL test](validation.md#local-checks) at `a7826850f312` used
one vehicle per selection with timed `VehicleLocationEvidence` rows. Repeat
[the saved-trip workflow](../geo/tests/test_trip_processing.py) with
`prepare_case_trips` then `process_trips` to completion (`vehicle-trips.v2`).
Check ordered `trip_sources` links and SHA-256 against originals. Run
`location_quality` v2 and `candidate_trips` v1 on the two exact triples.
The study mocked geographic lookup and made no external requests.

For each known road, use exact endpoints, the times above and middle x = 60
when available. Set y positive for North and negative for South. Retain
every path within the stated bound at x = 60. Generate a two-row trip for
missing samples.

| Middle y magnitude | Assumed error bound | Compatible paths per trip |
| --- | ---: | --- |
| 2 | 10 m | Generated road only |
| 1.2 | 10 m | Generated road only |
| 0.2 | 21 m | Generated road only |
| 0 | 23 m | Both |
| Absent | Exact endpoints | Both |

Two exact endpoints supported alternatives. Distinguishing one road required
a third sample. At x = 60 the roads are 44.48 m apart. Symmetric error
intervals stay disjoint below half that separation (about 22.24 m). This
assumes a complete graph, road travel and error only in latitude.
[Location quality](analysis-locations.md) lacks measured accuracy. Withhold
without independent bounds.

Six single matches and four pairs gave **14 paths to inspect** across ten related
trials. Picking the shortest missed one of two endpoint-only trips.
These counts establish neither review time nor field accuracy.

## When to withhold

- A midpoint at (60, 12) missed both roads. A to (130, 20) and B to A had
  no directed path. Adding unsampled bends (30, 24) and (90, 24)
  around the original southern midpoint gave a 1,737.26 m off-road path
  with identical observations. Even a single road match can mislead.
- Later graph v2 removed South. Applying it retrospectively forced North
  for the endpoints and lost every match for the southern triple. Reject
  a network whose coverage at the event date is unknown or incompatible.
- The trial withheld paths across gaps over 180 s. Gaps of 181 s and
  1,800 s remained within saved trips. At 3,601 s
  [trip processing](analysis-locations.md#automatic-vehicle-trips)
  saved a coverage gap. The 180 s study cutoff has no field calibration.
- An address-only midpoint with a [selected estimate](../geo/tests/test_map_geocoding.py)
  on North (`test-dataset-1`, street) lacked an error bound. The study withheld
  paths before and after selection. Clearing the estimate preserved the original.

## Reconsideration

Require independently recorded routes, source error bounds and dated network
coverage on authorized, held-out trips. Compare blinded review with Trips alone.
Require lower median review time, no increase in wrong conclusions, no
false single paths on ambiguous or off-network controls and retention of
the known road in every returned set. Report abstentions and set sizes by
gap, accuracy and road type. Reject a method that always abstains.

Any trial in Pandect must [retain](analysis.md#retained-processing) the exact
generation, ordered sources, checksums, estimate reviews, graph version,
method settings, exclusions and alternatives separately. Recheck case access
and versions at submission, execution, publication, read and export. Use
[bounded, recoverable jobs](background-tasks.md#saved-vehicle-trips) and
withhold incomplete results. Keep routing offline.
