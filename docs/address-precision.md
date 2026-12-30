# What does an address locate?

[Study #405](https://github.com/aaronspindler/pandect/issues/405) · 30 December 2026

**Separate the matched address from the position in trip review. Keep
junction and segment estimates in the offline trial.** No installed Pandect
reference currently supplies the connected roads those estimates need.
A location estimate cannot establish a visit, a route or occupancy.

## Repeat the comparison

From the [development environment](validation.md), generate Example Quay,
a fictional Ontario locality. There is no case input or provider configuration.

```sh
mkdir -p data/validation
DJANGO_SETTINGS_MODULE=config.tests.settings uv run --locked --env-file .env python -m geo.tests.address_precision > data/validation/address-precision.html
DJANGO_SETTINGS_MODULE=config.tests.settings uv run --locked --env-file .env python -m geo.tests.address_precision --json > data/validation/address-precision.json
uv run --locked --env-file .env python manage.py test --settings=config.tests.settings --noinput geo.tests.test_address_precision geo.tests.test_address_register geo.tests.test_address_assessments geo.tests.test_address_review
```

Open the HTML offline. Tab to a report and use Enter or Space to compare
its source line, recognized components, gaps and competing candidates.
The last disclosure contains the complete synthetic source and road paths.
The JSON keeps the exact text and checksum, version, synthetic reference date,
node coordinates, candidates and each result. Everything is generated in
code. No downloads, tiles, scripts, credentials or case writes are needed.

| Reports | Current trip check | Additional local reference |
| --- | --- | --- |
| 1–2, two units | Two records, one location | Unit matches, same building or access estimate |
| 3, omitted unit | Shared location, no unique postal match | No unit inferred |
| 4, unknown unit | House without that unit rejected | Gap retained |
| 5, Oak at Elm | Street point rejected | Junction B |
| 6, Oak between Elm and Pine | Street point rejected | Path B–C–D, including the bend |
| 7–12 | Six gaps | Duplicate streets, absent endpoint, overpass, bare name, repeated endpoint and ambiguous cross street remain open |

The comparison runs the application’s address assessment against generated
geocoder replies and a temporary SQLite register built with the normal importer.
Only lines 1–3 support a building estimate. **Neither method assigned a
building to any of the other nine lines.** Count one further location search
for each report without a usable estimate. That falls from nine to seven
of twelve, with two additional shapes to inspect. This measures queue size. Time savings and real-world accuracy are unknown.

## Boundaries

The two wordings are `Oak Street at Elm` and `Oak Street between Elm and Pine`.
Locality and version come from this fixture. Match each name in full without
expanding the query. Check the SHA-256 digest of the full dated road and node
reference first. Removing one of two same-name roads can create a false match.
A changed path can lose a bend even when the IDs stay the same. Require unique
roads, one shared node per named crossing, distinct limits and a complete
ordered path. Keep intervening vertices. A
crossing on a drawing can be an overpass. The diagram uses local metres and
never turns the segment into a latitude and longitude. Missing or changed
connections leave a gap. Rebuild a separate output to compare a new version.

The [Georef parser](https://github.com/datosgobar/georef-ar-address/blob/master/README.md#L63-L76)
informed the three description types. The
[ABR result](https://github.com/digital-go-jp/abr-geocoder/blob/198d4eb0749fdd577ca47be6205a5cac93483675/abrg/internal/model/geocode.go#L1-L13)
informed the two precision fields. Neither project supplies code or data
to this test. A [Nominatim result](https://nominatim.org/release-docs/latest/api/Output/)
can give an object centroid. It cannot by itself establish those junctions.

The [June 2026 Canadian register guide](https://www150.statcan.gc.ca/n1/pub/46-26-0002/462600022026001-eng.htm)
describes representative building and blockface points. Use the
[existing local register rules](analysis-locations.md#optional-local-national-address-register)
for dated coverage, installation, attribution, Yukon terms and recovery.
The [licence](https://www.statcan.gc.ca/en/terms-conditions/open-licence)
prohibits linking for identification of people or organizations, including
businesses. No production register rows or real network data enter the trial.

No external quota or charge applies to the generated comparison. Qualifying a
real locality would require permission to retain and display dated road data,
checking disconnected ways, ambiguous names, missing coverage and overpasses
after each refresh, and preserving older versions with reviews. Stop if rights,
connectivity or freshness cannot be established. There is no intake or
background service for this trial. The [trip workflow](maps.md#local-address-lookup)
keeps reported coordinates and explicit choices ahead of automatic estimates.
