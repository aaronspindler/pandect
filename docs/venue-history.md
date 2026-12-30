# Compare two dated maps of a shop

[Study #385](https://github.com/aaronspindler/pandect/issues/385) · 30 December 2026

**Keep typed IDs and manual inspection. Defer automatic links, case integration
and imagery intake.** The shortlist recovered six review leads missed by IDs,
but its first choice at one address was a different unit. A mapped object can
persist through a replacement tenant. Even a clear tag edit cannot establish
a business identity, occupancy, a visit or the date of a real-world change.

## Repeat the offline review

In the [development environment](validation.md), generate the Quay fixtures.

```sh
mkdir -p data/validation
DJANGO_SETTINGS_MODULE=config.tests.settings uv run --locked --env-file .env python -m geo.tests.venue_study > data/validation/quay.html
DJANGO_SETTINGS_MODULE=config.tests.settings uv run --locked --env-file .env python -m geo.tests.venue_study --features-only > data/validation/shops.html
DJANGO_SETTINGS_MODULE=config.tests.settings uv run --locked --env-file .env python -m geo.tests.venue_study --partial > data/validation/gap.html
uv run --locked --env-file .env python manage.py test --settings=config.tests.settings --noinput geo.tests.test_venue_history geo.tests.test_venue_references geo.tests.test_venue_aerial
```

Open the HTML locally. Use Tab, arrow keys, Enter and Space. The file contains
only generated data and its own script. It needs no case, map service, image
server or key. No file or provider URL can be submitted.

1. Compare Lantern Books and Lightship Books. The name changes on `node/11`.
   At Poppy, both name and category change on `node/41`. In the constructed
   example a replacement tenant is possible. Neither set of tags resolves it.
2. Choose Main Bake. The 4 m candidate agrees on unit A. **Next** shows a
   shop just 1 m away in unit B. Choose **Keep separate**, then **Leave open**.
   Download the review JSON from **Review history**. Each revision includes
   the time of the decision, feature references and comparison mode. The
   export retains the ordered revisions and both source records together.
   Reloading clears page state. No map or observation changes.
3. At Kite the earlier unit is missing. Two later units tie. At Box a 20 m
   footprint has two possible 10 m parts. Keep both possibilities. Fig's
   outline changes at a fixed centre. Blue Cycle's label shifts 32 m under
   the same ID. None of these edits alone establishes a move or split.
4. At Pencil, `node/51` and `way/51` share digits only. Inspect `way/151`.
   At Old Rope, switch to **All map labels** to find the 41 m candidate
   outside the shortlist. A missing label at Dune leaves the question open.
5. Expand **Retained maps, coverage and observation** for the exact sources.
   Compare the partial example. It withholds suggestions even when matching
   IDs exist. The image controls work independently.

## Coverage and source integrity

The [comparison](../geo/tests/venue_history.py) takes two generated
[historical replies](../geo/tests/venue_examples.py) in the same case.
Each is centred on L-17 at 43.65° N, 79.38° W with a 500 m radius.
Map A requests 1 February 2024 at noon UTC and Map B one year later.
Each dataset timestamp is 2 February at midnight UTC, with fixture retrieval
on 3 February at 10:00 UTC of that year. Keep those clocks distinct.

Verify each SHA-256 and reject changed bytes, duplicate references, unsupported
geometry and mixed cases. Withhold comparison for incomplete results, missing
attribution or source references, unordered or unsupported dates, differing
sources, dataset versions, areas or filters. A successful query still has
[coverage limits](analysis-geographic-context.md#what-a-result-means).
Use at most 32 generated shop points or rectangular ways and 32 KiB per
response, or 1,024 pairs. This small example accepts no external geometry.

A [separate Django test](../geo/tests/test_venue_references.py) substitutes
only the service replies. It runs both dated lookups through the existing
worker and isolated parser with tiles disabled. It verifies both retained
downloads and follows each run's source ID to the same original observation.
A viewer can inspect but cannot edit. A foreign case owner, revoked viewer,
changed observation or damaged reference cannot reopen the affected source.
No case review is stored by this study. A future workflow must resolve both
originals and current case permissions again for each read, revision and
export. Never use the standalone example to hold case material.

## Did the ranking help?

Compare [element type and ID](https://wiki.openstreetmap.org/wiki/Data_Primitives)
within a source first. Otherwise consider centres within 25 m. Units count
3 points, names 2, categories and street addresses 1 each. Exact case-insensitive
agreement adds the weight, conflict subtracts it and unknown contributes zero.
Break score ties by distance rounded to metres. Keep equal ranks and disclose
ties crossing the three-candidate limit. Distances use the point or mean of
four corners. These weights are trial choices, without probabilistic meaning.

The [fixed answer key](../geo/tests/test_venue_history.py) contains 11 pairs
worth inspecting across 11 earlier and 14 later features. It includes both
Kite units and both possible Box parts. A review lead concerns the mapped
object only.

| Mode | Pairs shown | Unrelated pairs shown | Missed leads | Correct / mistaken selections under a forced rule | Chromium / WebKit traversal |
| --- | ---: | ---: | ---: | ---: | ---: |
| Typed ID | 4 | 0 | 7 | 4 / 0 | 29 / 24 ms |
| Nearby and tags | 13 | 3 | 1 | 6 / 1 | 32 / 36 ms |
| Inspect all | 154 | 143 | 0 | 7 / 0 | 301 / 363 ms |

The stress test selects a sole typed ID or a unique first rank. For all
labels the scripted manual screen requires an identical ID or matching name,
address and category with the earlier unit if known. It selects only a single
survivor. Ties stay unresolved. The shortlist's sole candidate for Wool was
in unit 2 instead of unit 1. The exercise makes **no automatic selection**.

Times are local Playwright medians across three rotating runs per mode on
the features-only page. For each earlier feature the script selected the
shop, read the displayed pair and advanced until **Next** was disabled.
There were 0, 4 and 143 advances respectively. This measures interface work,
including automation overhead. Human review speed and accuracy remain
unmeasured. Recheck with independent reviewers and representative permitted
data before adopting the method.

## Compare the Lantern Books entrance

The [paired exercise](../geo/tests/venue_aerial.py) generates two local
north-up PNGs with WGS84 world files and per-tile metadata. Both panels show
the same 24 × 16 m ground window. Their resolutions are 0.2 and 0.1 m per
pixel with ±1 m alignment uncertainty each. Download the PNG, matching
`.pgw` and JSON for either panel. Verify the PNG digest and open with
longitude then latitude (EPSG:4326). The six world-file lines give the
pixel steps, rotations and upper-left pixel centre. The JSON labels its
footprint and tile bounds separately as west, south, east and north offsets
in local metres from L-17. Ground distances use a local spherical
approximation about that point.

- **Gate** shows the striped arm across the lane and then beside it.
  The capture windows at that point are 6–7 January 2024 and 18–19 January
  2025. Publication dates are 12 March 2024 and 20 April 2025.
- **Roof** shows a 1 m registration shift on unchanged construction.
  **Tree** has a different shadow, with a second capture date in mosaic B
  on 1 February 2025. Neither establishes a physical alteration.
- **West edge** has only A coverage. **North corner** lacks a tile in B.
  **South corner** has imagery with unknown acquisition. Keep these gaps
  distinct. No tile, metadata link or other asset is fetched.

## Sources and rights

The fixtures contain no third-party tiles, photos, map extracts or provider
code. They incur no service charges. Before any real comparison check each
source's retention and reuse terms and preserve its attribution. OpenStreetMap
data is subject to [ODbL and attribution requirements](https://www.openstreetmap.org/copyright).
Keep case observations local.

[Hootenanny's POI rules](https://github.com/ngageoint/hootenanny/blob/master/rules/Poi.js#L374-L419)
informed the separation of evidence and review. The small window did not
justify [changeset derivation](https://github.com/ngageoint/hootenanny/blob/master/docs/commands/changeset-derive.asciidoc)
or upstream edits. [GSI's paired view](https://maps.gsi.go.jp/help/intro/kinolist/5-hikaku.html)
informed the common extent. [LINZ's imagery guide](https://github.com/linz/imagery/blob/d968d355d41029a4ba64964ee19b419974670ddc/docs/usage.md#L1-L25)
distinguishes collections, items and assets. Its [metadata terms](https://github.com/linz/imagery/blob/d968d355d41029a4ba64964ee19b419974670ddc/README.md)
do not replace checking the rights, attribution and acquisition coverage of
each supplied image.
