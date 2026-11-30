# Public marketing pages

Django serves the public pages to guests and signed-in visitors. The header
links to **Features**, **Examples**, and either **Sign in** or **Open workspace**.
The footer links directly to each investigation type, both practical guides,
Trust, Roadmap, and the open-source repository. Public examples use fictional
records and reviewed design illustrations.

| Route | Purpose |
| --- | --- |
| `/` | Conversations first, followed by Vehicle locations and Documents. Select a different example with `?example=vehicle-locations` or `?example=documents`. |
| `/investigations/` | Example directory and links to the four walkthroughs. |
| `/evidence/` | Features, with an example beside each method, report, or import, and a cited Case Chat reply. |
| `/trust/` | Case access, originals, retention and approval of external processing. |
| `/roadmap/` | Planned work and open questions. |
| `/getting-started/` | Your first case, from adding the messages and an invitation to opening the exact source. Linked from Conversations and Vehicle locations. |
| `/sharing-records/` | Select records and preview the excerpts a packet recipient will see. Linked from Trust and the Features entry for preparing a copy. |
| `/examples/invitation.pdf` | The fictional three-page invitation. The reader link opens page 2. `?download=1` downloads the same document. |
| `/examples/dinner-packet.html` | A fictional packet in the same self-contained HTML format recipients open offline. |

`/product/` permanently redirects to the homepage. Keep existing investigation
URLs, catalogue fragments, and homepage bookmarks working. The legacy
`#self-hosting` bookmark lands on **Open source on GitHub**.

## Investigation workflows

- **Conversations** follows a proposed change to dinner plans back to two original messages. Show the wide-screen conversation comparison first, then how a reviewer handles overlapping screenshots.
- **Vehicle locations** follows two address readings back to their source rows. A separate service-van log illustrates a trip on the map. Arrows follow reading order. The line colour and pattern encode the speed reported at the next point. An unresolved address breaks the line.
- **Messages and photos** places a gate report and a collected photo in Chronology. The photo metadata leaves capture time unknown.
- **Checking documents** follows a repeated website address back to its two mentions. Its occurrence alone leaves identity and ownership open.

## Investigation types

Each footer guide has a canonical URL in the XML sitemap. The opening excerpts
identify the file, page, row or entry used in the example.

| Guide | Public route |
| --- | --- |
| Personal timelines | `/investigations/personal-timelines/` |
| Workplace incidents | `/investigations/workplace-incidents/` |
| Vehicle and fleet investigations | `/investigations/vehicle-and-fleet/` |
| Property claims | `/investigations/property-claims/` |
| Consumer disputes | `/investigations/consumer-disputes/` |
| Public records | `/investigations/public-records/` |
| Infidelity | `/investigations/infidelity/` |
| Child support | `/investigations/child-support/` |
| Spousal support | `/investigations/spousal-support/` |

## Page content

Page copy and illustration captions live in `marketing/content/`. Content
links use a named Django `route` with optional `query` and `fragment` fields,
so they follow the application's URL prefix. External links use an absolute
`target`.
`marketing/catalogue.py` supplies the capability directory. Select the featured
example and evidence family on the server so links, source disclosures, and
the invitation work without JavaScript. Full-size image links open the image
directly, with an in-page dialog when supported. Reviewed public artwork belongs
in `marketing/static/marketing/examples/`. Keep case material and validation captures
outside public assets. The invitation is typeset from its public source in
`marketing/invitation.py`.
The public dinner packet passes fixed exhibits from the sharing guide to the
product's packet renderer. It reads no case records.

## Search discovery and sharing

`PANDECT_PUBLIC_ORIGIN` sets canonical URLs, Open Graph URLs, and the sitemap
origin. Set it to `https://openpandect.com` for the official deployment.
`/sitemap.xml` lists the canonical public pages. Homepage selections, catalogue filters, and tracking
parameters retain the base page's canonical URL.

The application serves a permissive `/robots.txt` with a sitemap link and adds
`X-Robots-Tag: noindex` to private routes. Case authorization protects private
material. Check deployed crawler access separately because Cloudflare can change
robots directives and enforce bot restrictions. [Cloudflare robots guidance](https://developers.cloudflare.com/bots/additional-configurations/managed-robots-txt/) · [OpenAI crawler guidance](https://developers.openai.com/api/docs/bots)

## Evidence and analysis catalogue

`marketing/catalogue.py` owns public catalogue wording by evidence kind,
operation, report, and import. Method kinds and inference requirements come from
operation definitions. `?type=` filters work without JavaScript. Keep each
method's outcome and setup visible, with inputs, limits, and uncertainty in
**How it works**. Include the method name in the disclosure's accessible name.
Preserve method and evidence-kind anchors on the complete catalogue.

Use **Included**, **AI optional**, **Requires AI setup**, and **Geographic setup**
according to each method's requirements. Compare copy with the owning guide and
catalogue tests when capabilities change.

## Content boundaries

Describe supported features separately from optional setup and planned work.
Case Search uses a private Cloudflare index per enabled case. **Search evidence
across cases** queries eligible cases the investigator can access. Describe
coverage and link to the original sources. [Cloudflare AI Search](cloudflare-search.md)

Preserve uncertainty in descriptions of candidate trips, plate readings,
identifier matches, inferred sessions, and model suggestions. See the owning
guides for evidence, access, and analysis claims. [Evidence](evidence.md) · [Cases](cases.md) · [Analysis](analysis.md) · [Maps](maps.md)

Managed hosting is planned, with no published launch date or pricing. Keep the
public roadmap and [reusable copy](marketing-copy.md) aligned with the
[analysis roadmap](evidence-analysis-roadmap.md) and implemented workflows.

## Validation

Run sequentially against the [development PostgreSQL test setup](development.md).

```sh
uv run --locked --env-file .env python manage.py test --settings=config.tests.settings marketing.tests config.tests.test_product_access --noinput
uv run --locked --env-file .env python manage.py test --settings=config.tests.settings marketing.tests.browser --noinput
```

The browser suite covers the server-rendered journeys and the enhanced image viewer. Review captures using the
[browser validation guide](validation.md#browser-checks) and
[design review](../DESIGN.md#completion-and-design-review).

After release, verify public pages, `/sitemap.xml`, and `/robots.txt` through
the HTTPS edge. Check status, canonical URLs, and effective crawler access.
Operators with verified site access can submit the sitemap and track index and
search coverage. [Google Search Console](https://search.google.com/search-console/) · [Bing Webmaster Tools](https://www.bing.com/webmasters/)
