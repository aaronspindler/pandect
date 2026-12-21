# Pandect interface design standard

Design for the investigator checking a statement against a source. At every
point the investigator should know which case is open, what they are reading,
where it came from and how to get back. Apply the [project principles](PRINCIPLES.md)
and the [screen specifications](docs/interface-design.md) together.

## Principles

1. **Start with the records.** Show the original wording, page, image, recording
   or observation at a useful size. Put the most relevant action within reach.
   A new case can start with a file, an import or a manually entered record.
2. **Keep an investigation connected.** A finding has citations. A message has a
   surrounding conversation. A person has linked originals. Provide real links
   between them and a way back to the same selection, filter and page.
3. **Make authorship visible.** Distinguish original content, extraction,
   investigator assertions and AI suggestions at the point of reading. Keep
   contested interpretations, missing times and incomplete coverage visible.
4. **Spend space on the task.** Use a stable navigation area, compact aligned
   lists and an open reading surface. Avoid decorative panels, charts, gradients,
   nested cards and oversized headings. A divider can separate two groups.
5. **Keep decisions explicit.** Reveal secondary settings on demand. Leave
   consequences, privacy boundaries, incomplete selections, permission limits
   and the next action visible at the decision.

## Visual foundations

[Tokens](ui/static/ui/tokens.css) define colors, type families, corner radius
and shadow. [Primitives](ui/static/ui/primitives.css) provide the base typography,
focus treatment, icons and wordmark. The [app stylesheet](ui/static/ui/app.css)
owns shared forms, collection controls, notices and action styles. Put
screen-specific layout in the app that owns the screen.

| Purpose | Token | Light | Dark |
| --- | --- | --- | --- |
| Navigation and inset context | `--background` | `#f6f8fc` | `#0e121b` |
| Reading surface | `--surface` | `#ffffff` | `#151a25` |
| Hover | `--hover` | `#edf1f8` | `#202839` |
| Text | `--text` | `#151d30` | `#edf1fa` |
| Supporting detail | `--secondary` | `#525f77` | `#afbad0` |
| Decorative divider | `--divider` | `#dfe4ee` | `#2c3648` |
| Control boundary | `--boundary` | `#7c889f` | `#8190a9` |
| Action, focus and current position | `--accent` | `#354bd1` | `#a6b4ff` |
| Text on a filled action | `--accent-ink` | `#ffffff` | `#101936` |
| Selected surface | `--selected` | `#e7edff` | `#25335c` |
| Important and caution | `--warning` | `#915000` | `#ffc375` |
| Success | `--success` | `#076d56` | `#74dec1` |
| Destructive action or error | `--danger` | `#b2233d` | `#ff98a4` |
| Text on a filled destructive action | `--danger-ink` | `#ffffff` | `#320c17` |
| AI attribution | `--suggestion` | `#7741b0` | `#d4adff` |

Use indigo for actions, links and selection. Pair the active destination with
a marker and an accessible current state. Use **AI suggestion** alongside its
icon. A file-type icon can use color as a scanning aid. The accompanying label
still carries its meaning. Preserve path styles, patterns and a common map
backdrop for trip legends. Self-contained packets include their own colors and
a grayscale print treatment.

**Theme** follows the system by default. The investigator can select Light,
Dark or System in the app. [Theme initialization](ui/static/ui/theme.js)
reads a single appearance preference before paint and follows changes from
other tabs. The setting belongs to this browser and origin. Never persist
case identifiers, evidence, queries or other private material with it.
The site follows the system when storage or scripts are unavailable.
The operator console retains Django's own theme control.

- Use the local Hubot Sans for the wordmark and headings, system sans for
  controls and prose, and local JetBrains Mono for code, checksums and short
  source references. Keep system fallbacks and the
  [bundled font licenses](docs/marketing.md). Use tabular figures for times.
- Body text starts at `1rem/1.5`. Use `0.875rem` for supporting labels,
  `0.9375rem` for compact record titles and `1.25rem` for section headings.
  Most page headings span `1.5–1.875rem`. Use semibold emphasis sparingly.
- Start with a quarter-rem spacing unit. Use `0.5–0.75rem` between controls,
  `1–1.5rem` between related groups and wider gutters when space permits.
  Use the shared `0.5rem` radius for controls. Reserve shadows for overlays.
- Use the [local Tabler sprite](ui/static/ui/icons/README.md) via
  [the icon component](ui/templates/ui/components/icon.html). Give icon-only
  actions an accessible name and a visible explanation on hover or focus.
  Keep custom tooltips within the viewport, hoverable and dismissible.
- Preserve the proportions of the [arch](docs/design/brand/pandect-arch/README.md).
  The web wordmark uses the silhouette beside live lettering. Keep the name
  **Pandect** on the link and readable text in forced colors. Preserve original
  artwork and app icons independently of the web treatment.

## Marketing identity

Introduce Pandect with a concrete investigative question and a way to check
the record. Use fictional material with visible provenance. Keep the relevant
source action near the claim. Give reviewed product illustrations a caption,
accessible description and a full-size link. Use the same arch, type and theme
as the workspace. Leave room for a larger opening statement on public pages.

Share the header, footer and section rhythm. Show prerequisites and limits
where a visitor evaluates a capability. Keep examples, filtering and setup links
usable without scripts. Reflow columns into reading order on narrow screens.
See the [marketing guide](docs/marketing.md) for routes and content.

## Layout and density

- At `72rem` and above, a `13.75rem` sidebar groups destinations by task.
  At smaller widths, keep the case switcher, overview, Evidence, Processing,
  Menu and account near the top. Menu exposes the same case destinations.
  The case header keeps search beside the case name or directly below it.
- Use the available pane width to determine whether controls fit together.
  A desktop reader can have a phone-width collection. Collapse secondary
  filters and stack row metadata in that pane. Keep active criteria visible.
- At least `72rem` wide and `36rem` tall, the selected original sits beside a
  fluid list of `21–26rem`. With less space, give each page the full width
  and return to the list through the reader. Let zoom reflow the workspace.
- Aim for 12 full Evidence rows at `1440 × 900` and 14 at `1440 × 1024` with
  ordinary synthetic titles at default zoom. Let rows grow for source context,
  long names and text enlargement. Keep the title a real link.
- Use open columns for related details and aligned tables for measurements.
  Keep prose close to `65–70ch` and most forms within `42rem`. Name scrollable
  regions and make them keyboard accessible.

## Accessibility

Target [WCAG 2.2 Level AA](https://www.w3.org/TR/WCAG22/). Automated checks and
keyboard journeys alone cannot establish conformance.

- Use a skip link, meaningful landmarks, one page heading, ordered subheadings,
  native links, forms and disclosures. Make core tasks usable without JavaScript.
- Maintain `4.5:1` text contrast and `3:1` for qualifying large text and essential
  control boundaries. Check selected, hover, error and dark states. Pair colors
  with text, shapes, indicators or underlines.
- Aim for `44 × 44` CSS-pixel standalone controls and record links. Desktop
  sidebar links can be denser with a fine pointer. Restore touch spacing on
  coarse pointers. Keep adjacent targets separate.
- Keep the `3px` focus outline and `2px` offset visible. Check every scroll
  region and sticky action row. Restore focus when closing a disclosure,
  dialog or comparison. Keep a focused input in place during live updates.
- Test `320px` reflow, `200%` text, `400%` zoom, reduced motion and forced colors.
  Provide keyboard alternatives to gestures, hover and dragging. Keep motion
  brief and optional. Never truncate the only accessible record name.
- Associate labels, help and errors. Preserve input on failure, focus the
  linked error summary and open the relevant controls. Support password
  managers, paste and standard autocomplete.
- Use a named native dialog for short edits and notes. Keep a full-page form,
  a clear way out, focus containment and return, and a warning for unsaved
  changes. Use dedicated pages for imports, approvals and deletion.

## Interaction and writing

Use verbs and the investigator's vocabulary. Label actions **Add evidence**,
**Open original**, **Invite collaborator**, **Save changes** or **Restore**.
Use the local display timezone and make precision explicit. A date alone is
a date. A missing time remains unknown.

| State | What the investigator needs |
| --- | --- |
| New collection | A useful first step permitted by the current role |
| No matches | Criteria and a way to broaden or clear them |
| Partial coverage | What was checked, what is missing and where to inspect it |
| Waiting or saving | A named operation and protection against repeat submission |
| Complete | An announced outcome next to the action and a link to the result |
| Failed or interrupted | What failed, what was retained and a recovery route |
| Read-only or revoked | Current permissions and safe navigation away from inaccessible data |
| Edit conflict | Proposed values alongside newer information and a fresh review |
| Archive or delete | Target, inventory where required, consequences, safe cancellation and a confirmed POST |

Only offer authorized actions. Repeat access checks on the server. Identify
each external destination, the material it receives and the user's choice
before transfer. Keep the original available when optional services are off.
Avoid exposing storage locations, credentials or internal error details.

## Evidence reader

Place the [original and citations](docs/interface-design.md#evidence-browsing-and-reading)
at the center of the workspace. Show the title, source type and relevant time
near the content. Keep a direct return, the full original and the findings
reachable. Original passages use a measure of `67ch` and a line height of `1.6`.
Provide a way to expand long filenames. Keep source history and checksums in
Info, with full inspection and copying available.

Preserve immutable originals, source anchors, attribution and processing
history. Keep extraction, investigator review and AI assistance identifiable.
A checksum establishes integrity only. Follow the [capture rules](docs/evidence.md#investigator-workflow)
and [deletion contract](docs/evidence.md#permanent-deletion). Offer a native
file picker alongside drop, and individual recovery for a batch. Never embed
untrusted documents, SVG or HTML directly in the application.

## Completion and design review

Walk through the task as an owner, editor and viewer as applicable. Inspect
empty, busy, success, partial, error and revoked-access states, including
full-page fallbacks and a return from a source.

Inspect `1440 × 900`, `1440 × 1024`, `768 × 1024` and `390 × 844` in both themes,
then test narrow widths and zoom. Check keyboard focus, names and announcements,
light and dark contrast, reduced motion and forced colors. Capture synthetic
examples and compare tasks, visible records and legibility with the previous
version. Follow the [coverage catalogue](docs/interface-review.md) and
[validation procedures](docs/validation.md). Report local and hosted results
separately and name any unverified behavior.
