# Checking a caption against daylight and station observations

[Study #294](https://github.com/aaronspindler/pandect/issues/294) · Ontario · 30 December 2026

**Keep both clock readings. Leave the snow claim open.** A local calculation
can compare the geometry of two proposed times. A dated station record can
supply context even when it lacks the observation a reviewer needs. Keep the
methods independent. Defer gridded estimates and automatic lookup.
[Public context in cases](https://github.com/aaronspindler/pandect/issues/233)
remains separate.

## Repeat the two exercises

In the [development environment](validation.md), render the fixed examples.

```sh
mkdir -p data/validation
DJANGO_SETTINGS_MODULE=config.tests.settings uv run --locked --env-file .env python -m geo.tests.event_conditions > data/validation/conditions.html
DJANGO_SETTINGS_MODULE=config.tests.settings uv run --locked --env-file .env python -m geo.tests.event_conditions --json > data/validation/conditions.json
uv run --locked --env-file .env python manage.py test --settings=config.tests.settings --noinput geo.tests.test_daylight geo.tests.test_hourly_weather geo.tests.test_event_conditions
```

Open the HTML locally. Tab to each disclosure and use Enter or Space.
The JSON preserves both instants, sources, units, raw station labels, flags,
exact requests, retrieval times and attribution. The [exercise](../geo/tests/event_conditions.py)
takes no case input and needs no key, tile, weather request or script.
Rerun it to regenerate either file. These are review fixtures, with no case
route, worker, evidence write or provider client.

## What could “5:56” mean?

The fictional permit gives 12 March 2026. A separate site plan puts a post
at 43.65° N, 79.38° W. Interpret the literal in `America/Toronto`, preserving
each UTC instant. Sample ±15 elapsed minutes at one-minute steps.

| Local | UTC | Geometric elevation and sampled range | True azimuth | Reference elevation |
| --- | --- | --- | --- | --- |
| 05:56 | 09:56 | −19.0° (−21.7° to −16.4°) | 76.4° | −18.6° |
| 17:56 | 21:56 | +13.9° (+11.3° to +16.4°) | 251.2° | +14.1° |

[Local method v1](../geo/tests/daylight.py) uses the
[NOAA fractional-year equations](https://gml.noaa.gov/grad/solcalc/solareqns.PDF)
in UTC with east-positive longitude, leap-year length and geometric solar
centre. The ranges describe clock uncertainty only. They exclude refraction,
terrain, weather and method error. See [NOAA’s limitations](https://www.gml.noaa.gov/grad/solcalc/calcdetails.html).
No independently supported date, location or zone means no calculation.
Retain both folds of a repeated hour and flag nonexistent readings.

For comparison, run [NREL SPA in pvlib 0.16.2](https://pvlib-python.readthedocs.io/en/stable/reference/generated/pvlib.solarposition.spa_python.html)
separately at the same instants and point, altitude zero and `delta_t=None`.
Compare geometric `elevation` and circular azimuth differences. Across all
17,544 UTC hours in 2024 and 2026, maximum absolute differences were 0.53°
and 0.57° respectively. The methods disagreed on horizon side 24 times,
all within 2° of the horizon. On 15 January 2026 at 22:00 UTC the estimates
were −0.09° and +0.18°. This single-site check gives no global error bound.

At 07:35 on 12 March the interval crosses the horizon. Withhold direction
if any sample lies below or within 2° of the horizon, or within 2° of
overhead. Compare only a vertical post on level ground in direct sunlight
with an independently oriented, measured shadow. Survey B gives 72° clockwise
from true north. The opposite solar bearing at 17:56 is 71.2°, with endpoints
68.4° and 74.0°. Indoors, cloud, terrain, reflections, artificial light,
tilt or uncertain orientation leave this inconclusive. A close match cannot
choose the time, authenticate a photo, locate its camera or place a person.

## Did it snow at the stage?

Separate fictional claim at 48.43° N, 89.19° W on 1 January 2024 at 12:07 UTC.
Rank the two supplied [station records](https://api.weather.gc.ca/collections/climate-stations?lang=en)
locally. Welcome Island (AUT) 6049443 was closer at 8,504 m than Thunder Bay
6048262 at 11,667 m. This shortlist gives no national nearest-station guarantee.
Welcome Island's `HAS_HOURLY_DATA` said `N` despite hourly dates spanning
1994–2026 and returned rows. The observation point was 36.4 m from the
catalogue position and 8,537 m from the stage. Retain both positions.

For the [hourly collection](https://api.weather.gc.ca/collections/climate-hourly?lang=en),
the trial used only station ID 6049443 and one explicit `UTC_DATE` per
request, with JSON and a one-row limit. No venue coordinates were sent.
The [replay](../geo/tests/hourly_weather.py) requires one matching feature,
station identifiers including `STN_ID` 4061, name and exact UTC hour.
Keep ties, gaps and signed observation-minus-claim differences.

| UTC | Station label | Difference | Air temperature | Precipitation |
| --- | --- | --- | --- | --- |
| 11:00 | 06:00 | −67 min | −9.4 °C | Unknown |
| 12:00 | 07:00 | −7 min | −8.8 °C | Unknown |
| 13:00 | 08:00 | +53 min | −8.6 °C | Unknown |

All three rows reported weather `NA` with no temperature, precipitation or
row flags. Missing amounts differ from zero. Keep any trace or estimate
flag with its value. Even a reported [precipitation amount in mm](https://www.canada.ca/en/environment-climate-change/services/climate-change/canadian-centre-climate-services/display-download/technical-documentation-hourly-data.html)
alone cannot establish snowfall at the camera.

- The [generic datetime query](https://api.weather.gc.ca/collections/climate-hourly/items?f=json&limit=1&CLIMATE_IDENTIFIER=6049443&datetime=2024-01-01T12%3A00%3A00Z)
  returned local noon, 17:00 UTC and −6.3 °C. Reject it. [Explicit UTC_DATE](https://api.weather.gc.ca/collections/climate-hourly/items?f=json&limit=1&CLIMATE_IDENTIFIER=6049443&UTC_DATE=2024-01-01T12%3A00%3A00)
  returned the requested noon UTC.
- On 1 July 2024 at 12:00 UTC, the station label was 07:00, Toronto civil
  time was 08:00 and precipitation was 0 mm. Preserve all three time fields.
- At 12:00 UTC on 1 January 1993 the query returned no rows. Missing,
  stale, duplicate, wrong-station or incomplete replies supply no substitute.

## Access, cost and boundaries

Data Source: Environment and Climate Change Canada and NAV CANADA.
Contains information licenced under the Data Server End-use Licence of Environment and Climate Change Canada.
The [licence](https://eccc-msc.github.io/open-data/en/licence/) permits
retention and commercial reuse subject to its terms, including attribution
and third-party rights. Retain the credit and licence URL in exports. No
endorsement is implied. The eight public checks needed no key and showed
no query fee. [GeoMet coverage and support](https://eccc-msc.github.io/open-data/en/msc-data/climate_obs/readme_climateobs-geomet/)
can change. Budget for catalogue refresh, flags, missing hours and schema
changes. Follow the [usage policy](https://eccc-msc.github.io/open-data/en/usage-policy/),
including an identifying user agent, normal caching and contacting the
service at 86,400 requests per day or above.

[Open-Meteo history](https://open-meteo.com/en/docs/historical-weather-api)
would send coordinates and return gridded estimates. It cannot recover a
missing station measurement. The [plans](https://open-meteo.com/en/pricing)
limit free noncommercial use to 10,000 calls per day and require Professional
or higher for commercial history. Recheck prices and [attribution terms](https://open-meteo.com/en/terms)
if a separate modelling question arises. No model was queried.

For a future case pilot, first preview the exact station, hours, destination
and limits. A station and time can reveal investigative interest. Require
owner approval and recheck [access and external services](cases.md#external-ai-and-hosted-search)
and [air-gap policy](operations.md#air-gap-mode) before every transfer.
Apply [the shared checks](https://github.com/aaronspindler/pandect/issues/260)
to submission, execution, retry, publication, inspection and export. Stop
on lost authorization or uncertain coverage. Preserve earlier observations
and corrections separately and leave saved results available offline.
