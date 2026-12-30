# Public marketing pages

Django serves the public pages to guests and signed-in visitors. The header
links to **Features**, **Examples**, **Your first case**, and either **Sign in** or **Open
workspace**. On narrow screens, the navigation moves below the logo. Keep
the arch and the full Pandect name on one line in the header and footer.
The footer links to the task-based example library, both
practical guides, Data and access, Roadmap, the self-hosting page, and the open-source
repository. Public examples use fictional records and reviewed product images.

| Route | Purpose |
| --- | --- |
| `/` | Product overview with a worked case, workplace and personal starting points, and three compact evidence examples. |
| `/investigations/` | Task-based index for the four walkthroughs and nine topic guides. |
| `/evidence/` | Everyday case work, then the tools, reports, and imports catalogue, with setup requirements and interface examples. |
| `/trust/` | Case access, originals, retention, and control of external services. |
| `/roadmap/` | Planned work and open questions. |
| `/self-hosting/` | Short operator overview and links to GitHub documentation. **Self-host Pandect** is in the footer. |
| `/getting-started/` | Your first case, with sample message excerpts and the reopening condition on page 2 of the safety hold notice. Linked from Conversations and Vehicle locations. |
| `/sharing-records/` | Select records and preview the excerpts a packet recipient will see. Linked from Trust and the Features entry for preparing a copy. |
| `/examples/safety-hold-notice.pdf` | A fictional three-page safety hold notice. The reader link opens page 2. `?download=1` downloads the same document. |
| `/examples/bay-4-packet.html` | The Bay 4 excerpts in the same self-contained HTML format recipients open offline. |

Home pairs the main action with a fictional North Quay case excerpt. The
messages, citations and PDF passage are selectable HTML drawn from the same
examples as the evidence selector. Keep each quotation with its author, time
and source row. The notice opens the cited PDF page directly. **Compare both
conversations** opens the full-size reviewed illustration. On narrow screens,
the case excerpt follows the main action. Workplace and personal examples
have equal prominence before the evidence selector.

`/product/` permanently redirects to the homepage. The legacy `#self-hosting`
bookmark lands on **Open source on GitHub** and `#self-hosting-heading` lands
on the footer. The original `/examples/invitation.pdf` and
`/examples/dinner-packet.html` addresses also serve the current sample files.

The homepage's evidence links select Conversations, Vehicle locations, or
Documents on the server without JavaScript. `?example=vehicle-locations#examples`
opens the vehicle example and `?example=documents#home-invitation-reader` goes
to the document illustration. `#home-conversation-comparison` stays on the
homepage's case excerpt. Preserve investigation URLs, catalogue fragments,
and the bookmarks used in guides and external links.

## Investigation workflows

| Walkthrough | Public route |
| --- | --- |
| North Quay warehouse | `/investigations/communications/` |
| Vehicle locations | `/investigations/vehicle-location/` |
| Messages and photos | `/investigations/incidents/` |
| Public procurement | `/investigations/osint/` |

- **North Quay warehouse** brings together the crew booking, Safety’s conditional
  reply and the written hold on Bay 4 after a forklift strike. The conversation
  comparison and screenshot overlap preserve message context. The PDF reader
  and sample packet show how to cite the reopening condition. The signed
  release and dispatch record would establish whether and when the hold was lifted.
- **Vehicle locations** traces two readings of the contractor’s van to their
  source rows. The north gate reading leaves access to Bay 4 unresolved. A
  separate fictional case at Glasswater Harbour maps estimated locations near
  a closed lane. Arrows follow observation order. The line colour and pattern
  encode the speed reported at the next point. An unresolved address breaks
  the line.
- **Messages and photos** places the report of a barrier across Bay 4 and the
  photo’s collection time in Chronology. The photo metadata leaves capture
  time unknown. The walkthrough links to published HSE findings from a
  separate forklift investigation.
- **Public procurement** traces a shared estimating-service address to the
  exact pages of two bids for a flood-pump contract. The auditor requests the
  original submissions and bidder declarations to check who prepared and
  approved each bid. The walkthrough links to a published U.S. Department of
  Justice contracting case.

## Topic guides

The example library groups cases by the task a visitor wants to do. Each guide
has a canonical URL in the XML sitemap and a return link to the library. Open
with a fictional case and readable excerpts identifying the file, page, row,
or entry. Show how to check the records and what the result leaves open.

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

Page copy and illustration captions live in `marketing/content/`. The example
directory, practical guides, Data and access, and Roadmap use the section
`jump` labels to link directly to the corresponding page fragments. Content
links use a named Django `route` with optional `query` and `fragment` fields,
so they follow the application's URL prefix. External links use an absolute
`target`.
`marketing/catalogue.py` supplies the capability directory. Select the featured
example and evidence family on the server so links, source disclosures, and
the safety hold notice work without JavaScript. Full-size image links open the image
directly, with an in-page dialog when supported. Reviewed public artwork belongs
in `marketing/static/marketing/examples/`. Keep case material and validation captures
outside public assets. The illustrations use the published fictional exchanges
and the shared light theme. The harbour is a schematic drawn without map tiles.
Keep the gap for the unresolved address and the distinction between receipt
and capture times in the chronology. The PDF illustration uses page two of
the public notice typeset by `marketing/safety_notice.py`. Check the dimensions,
captions and alternative text in `marketing/content/figures.json` with each update.
The public Bay 4 packet uses fixed exhibits from the sharing guide and the
same self-contained HTML and sandbox policy as downloaded packets. The policy
allows the embedded stylesheet for light mode, dark mode, and print.

Public pages use the shared [design system](../DESIGN.md) for type, icons,
focus indicators and colour. The system colour scheme applies unless a
visitor has chosen a light or dark theme in this browser. The shared
`ui/tokens.css` loads the two local fonts. The font directory contains
the upstream WOFF2 builds of Hubot Sans v1.0.1 and JetBrains Mono v2.304 with
their copyright notices and SIL Open Font License texts.
[Hubot Sans release](https://github.com/github/hubot-sans/releases/tag/v1.0.1) ·
[Hubot Sans license](../marketing/static/marketing/fonts/hubot-sans-OFL.txt) ·
[JetBrains Mono release](https://github.com/JetBrains/JetBrainsMono/releases/tag/v2.304) ·
[JetBrains Mono license](../marketing/static/marketing/fonts/jetbrains-mono-OFL.txt)

## Search discovery and sharing

`PANDECT_PUBLIC_ORIGIN` sets canonical URLs, Open Graph URLs, and the sitemap
origin. Set it to `https://openpandect.com` for the official deployment.
`/sitemap.xml` lists the canonical public pages. `/sitemap.xml/` permanently
redirects to `/sitemap.xml`. Homepage selections, catalogue filters, and
tracking parameters retain the base page's canonical URL.
Write page titles, descriptions, and sharing metadata for each page's purpose.
Lead the homepage and its metadata with investigation and evidence analysis.
Describe AI through the work it supports, such as answering case questions with
citations. Keep source and license information in the footer and on Self-hosting.

The application serves a permissive `/robots.txt` with a sitemap link and adds
`X-Robots-Tag: noindex` to private routes. Case authorization protects private
material. Check deployed crawler access separately because Cloudflare can change
robots directives and enforce bot restrictions. [Cloudflare robots guidance](https://developers.cloudflare.com/bots/additional-configurations/managed-robots-txt/) · [OpenAI crawler guidance](https://developers.openai.com/api/docs/bots)

## Evidence and analysis catalogue

The Features page introduces everyday case work ahead of the reference list.
`marketing/catalogue.py` owns public catalogue wording by evidence kind,
operation, report, and import. Method kinds and inference requirements come from
operation definitions. The page links directly to reports, imports, service
requirements and formats. The `?type=` links return to `#evidence-types`
with the selected family and its tools, including without JavaScript.
With JavaScript enabled, visitors can filter the current family's tool names
and descriptions as they type. This runs in the browser and leaves the URL
unchanged. Following a bookmarked tool clears a filter that would hide it.
Keep each method's outcome and setup visible, with inputs, limits and uncertainty in
**How it works**. Include the method name in the disclosure's accessible name.
Preserve method and evidence-kind anchors on the complete catalogue.
Cover each **Add evidence → Import records** option, including Instagram
messages, call history and [supplied public Telegram channels](telegram.md).
List the channel pilot under Documents with the local storage requirement
and partial coverage. Message CSV and HTML share one catalogue entry.
Use the parser limits for [audio metadata](original-previews.md#recordings)
and [English transcription](analysis-extraction.md#transcription-and-audio-measurements)
separately.

Use **Included**, **AI optional**, **Requires AI setup**, and **Geographic setup**
according to each method's requirements. Compare copy with the owning guide and
catalogue tests when capabilities change.

## Content boundaries

Describe supported features, optional setup, and planned work clearly. Explain
which services need operator setup and what they may receive. Show how owners
can turn off the case's optional external services and how operators can block
those services across the installation.
Case search covers one case at a time. Exact text search works locally.
When enabled, [Cloudflare AI Search](cloudflare-search.md) automatically indexes
eligible text and metadata in a private case index. Submitting a search also
requests related passages unless the investigator chooses **Local only**.
Describe coverage and link to the original sources. Explain that disabling
external services retains the index until the owner requests deletion and
Cloudflare confirms removal.
Public pages use **Case Chat** for the workspace's [Evidence chat](analysis.md#evidence-chat).
Use the workspace label when giving navigation instructions.

Preserve uncertainty in descriptions of candidate trips, plate readings,
identifier matches, inferred sessions, and model suggestions. See the owning
guides for evidence, access, and analysis claims. [Evidence](evidence.md) · [Cases](cases.md) · [Analysis](analysis.md) · [Maps](maps.md)

Managed hosting is planned, with no published launch date or pricing. Keep the
public roadmap and [reusable copy](marketing-copy.md) aligned with the
[analysis roadmap](evidence-analysis-roadmap.md) and implemented workflows.

## Validation

Use the [disposable PostgreSQL setup](validation.md#local-checks) and
[browser prerequisites](validation.md#browser-checks). Run the suites sequentially.

```sh
uv run --locked --env-file .env python manage.py test --settings=config.tests.settings marketing.tests config.tests.test_product_access --noinput
uv run --locked --env-file .env python manage.py test --settings=config.tests.settings marketing.tests.browser --noinput
```

The browser suite covers the server-rendered journeys and the enhanced image viewer. Review captures using the
[browser validation guide](validation.md#browser-checks) and
[design review](../DESIGN.md#completion-and-design-review).

For font packaging changes, run `make compose-smoke`. In the non-debug build,
check that the two hashed WOFF2 URLs in the collected tokens stylesheet return
`200` with a font content type. Check readable fallback when the fonts are blocked.

After release, verify public pages, `/sitemap.xml`, and `/robots.txt` through
the HTTPS edge. Check status, canonical URLs, and effective crawler access.
Operators with verified site access can submit the sitemap and track index and
search coverage. [Google Search Console](https://search.google.com/search-console/) · [Bing Webmaster Tools](https://www.bing.com/webmasters/)
