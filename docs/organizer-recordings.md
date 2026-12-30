# Check an organizer’s recording

**Use a supplied link. Defer public video search in Pandect.** In the
[Quay lights trial](#quay-lights-trial) one search added no verified link.
The relevant recording appeared after the event. The only event-day result
had the right title and the wrong organizer.

## Check a link by hand

1. Start with a [permitted program or revision](evidence.md#public-profiles-and-posts).
   Identify the specific session, organizer, venue and advertised time, with
   its timezone. A schedule alone cannot establish what happened.
2. Confirm the recording address with the organizer independently of the
   search result. Check the destination before opening any link. A browser
   visit contacts the site and may disclose account, device and network
   information. Skip it when offline or when the visit is not authorized.
3. Check the recording yourself. Compare a session code, room and what was
   presented. Use the player’s [Start at](https://support.google.com/youtube/answer/57741?hl=en)
   option for the playback position. Record the end of the interval separately.
   A position is elapsed time in that particular recording. Cuts or a late
   start can break any relation to wall time.
4. If permitted, mark the supplied program [Important](cases.md#important-items).
   An owner or editor can add a dated note with the independently supplied
   public address, interval, observation time, what they saw and any uncertainty.
   Exclude access tokens, tracking parameters and provider search data.
   A viewer can read the note. It can travel with a private case transfer
   and be searchable, including through enabled external services.

The note records the investigator’s observation. It preserves neither the
player nor the video. Check again before relying on the link. Leave a
private, removed or changed segment unverified. A matching session does not
identify a person or establish attendance. Pandect does not open the link,
embed a player, fetch captions or start a collection job.

## Quay lights trial

East Arts is a fictional public organizer in Toronto. The first notice
advertised *Harbour engineering* on 16 April 2027 at Pier 4. The revision
moved the program to the Assembly hall and opened with *Night ferries*.
All dates in the exercise use EDT (UTC−04:00).

| Observation | Local date or position | Source |
| --- | --- | --- |
| Revised program EA-417 | 17 April at 20:00 | Supplied notice |
| Upload | 25 April at 08:00 | Organizer’s account |
| Publication | 26 April at 13:00 | Simulated listing EA17 |
| Search observation | 1 May at 12:00 | One generated page |
| Title and evening departures | 12:40–12:55 into EA17 | Reviewer’s check |

The recording date remains unknown. In both paths a reviewer supplies the
same 760-second position. The page contains invented observations, no video.
The title, program code and subject support the revised opening session.
West Kayak’s WK09 shows a kayak launch even though its title also reads
*Quay lights*.

| Route | Listings to inspect | Verified fixture links | Keyboard actions |
| --- | ---: | ---: | ---: |
| Supplied EA17 | 1 | 1 | 1 |
| One page from 17 April to 1 May | 2 | 1, the same EA17 | 4 |
| Event day only, separate window check | 1 | 0 | — |

From the focused disclosure press Enter. For search, press Tab twice to
choose East Arts, then Enter. In ten alternating offline runs per route after
warm-up, median time to expose and read the observation programmatically was
2.4 vs 4.9 ms in Chromium and 2.5 vs 5.2 ms in WebKit. These timings exclude
page load, network, typing the query and human judgment. Both paths require
15 seconds of playback at normal speed to cover the interval. No human
reviewer was timed. Search could help when no address is supplied. This
fixture does not measure how often that happens.

The [tests](../socialmedia/tests/test_recording_links.py) distinguish an
empty window from timeout, quota exhaustion, expired or incomplete metadata.
All withhold listings. Discard a failed page and leave the gap open. No
automatic retry or second page follows. A supplied address stays separate.
The private transfer check keeps the program and note, without search results.

Run the [exercise](../socialmedia/tests/recording_links.py) from the project
root with the [validation environment](validation.md#local-checks). Open the
created file locally. The HTML has no script or external resources.

```sh
mkdir -p data/validation
DJANGO_SETTINGS_MODULE=config.tests.settings uv run --locked --env-file .env python -m socialmedia.tests.recording_links > data/validation/recording-links.html
uv run --locked --env-file .env python manage.py test --settings=config.tests.settings socialmedia.tests.test_recording_links
```

## Public source check

On 30 December 2026 UTC the [City of Toronto](https://www.toronto.ca/city-government/council/council-committee-meetings/watch-toronto-city-council-live/)
identified its council channel, covered committees and agenda links. One
ordinary web search, `site:toronto.ca "Budget Committee" "January 15, 2025" Toronto budget YouTube`,
returned ten City links. The [item history](https://secure.toronto.ca/council/agenda-item.do?item=2025.BU8.1)
confirmed consideration on 15–17 January and deferral to 24 January. The
[later agenda](https://secure.toronto.ca/council/report.do?meeting=2025.BU9&type=agenda)
also referenced 15 January. The earlier agenda was unavailable to this check
(HTTP 403). No recording or position was verified. This limited search cannot
establish that a recording is absent. No YouTube API or media request was made.

## Why defer the API

Terms and coverage checked on 30 December 2026 UTC for
[#298](https://github.com/aaronspindler/pandect/issues/298) and the
[shared source checks](https://github.com/aaronspindler/pandect/issues/260).

- YouTube [search.list](https://developers.google.com/youtube/v3/docs/search/list)
  could use one public phrase, video type, publication bounds and optionally
  a known channel ID. A [result](https://developers.google.com/youtube/v3/docs/search)
  can identify a video and channel, title, description, thumbnails and a
  resource timestamp. It cannot supply the reviewer’s cue. Never send case
  material to test a query.
- A live pilot needs a [registered project and key](https://developers.google.com/youtube/v3/getting-started).
  The [default search bucket](https://developers.google.com/youtube/data/determine_quota_cost)
  allows 100 calls per project per day. Each page consumes a call. The quota
  guide gives no per-call price. A [quota error](https://developers.google.com/youtube/v3/docs/errors)
  leaves the result unknown.
- The [developer policies](https://developers.google.com/youtube/terms/developer-policies)
  require clear YouTube attribution and unmodified search results. They
  restrict aggregation and derived data. Limited public API data must be
  refreshed or deleted within 30 calendar days. Do not copy audiovisual
  content without prior written approval. [Caption download](https://developers.google.com/youtube/v3/docs/captions/download)
  requires permission to edit captions. The exercise uses no API content.
- A future trial would need approved display and retention terms, an isolated
  temporary result view, expiry and deletion checks covering logs and backups,
  quota accounting and a support path for unavailable videos. Keep provider
  material out of evidence, indexing, model inputs and exports. Recheck
  current access, owner approval, [case settings](cases.md#external-ai-and-hosted-search)
  and [air-gap mode](operations.md#air-gap-mode) before any transfer.
  Reconsider only if representative, authorized cases without supplied links
  yield additional verified sessions at a measured saving in review time.
  There is no new configuration or integration.
