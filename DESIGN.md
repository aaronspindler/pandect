# Pandect interface design standard

Apply the [project principles](PRINCIPLES.md) through these interface standards.
See [screen specifications](docs/interface-design.md) and
[validation procedures](docs/validation.md).

## Principles

- Give each screen a task, title, and primary action. Keep controls beside their
  material, choose sensible defaults, and ask only for necessary decisions.
  Simplify confusing interactions before adding explanations.
- Open cases to **Case Tools**, with direct links to **Findings**,
  **Conversations**, **Trips**, and **Images**. Keep **Evidence** and
  **Processing** directly available. Processing owns active work, history, and
  rerun controls.
- Favor compact navigation, aligned rows, and progressive disclosure. Use strong
  hierarchy and consistent controls. Let evidence, source references, and useful
  actions establish the product's investigative character; decoration must not
  compete with reading or imply capabilities the product does not have.

## Visual foundations

Use warm paper and oxblood in light mode, and charcoal, ivory, and muted rose in
dark mode across public pages, authentication, and investigator screens. Shared
semantic colors and system fonts live in `ui/static/ui/primitives.css`.
Surface-specific styles adapt layout and density using those foundations.
Avoid one-off page palettes, remote fonts, arbitrary spacing, and dependencies
added only for styling.

| Role | Light | Dark |
| --- | --- | --- |
| Page background | `#F7F4EE` | `#171419` |
| Content surface | `#FFFCF7` | `#211D24` |
| Primary text | `#271F25` | `#F1E9DA` |
| Secondary text | `#60515A` | `#C6B8BE` |
| Decorative divider | `#DDD2CD` | `#423841` |
| Control boundary | `#85736C` | `#9A8791` |
| Action and focus | `#692D39` | `#E6ABBA` |
| Text on filled action | `#FFFFFF` | `#251820` |
| Selected surface | `#F0E1E4` | `#392730` |
| Destructive text and fill | `#B42318` | `#FF8A80` |
| Text on filled destructive action | `#FFFFFF` | `#2C1514` |
| Success text | `#16743A` | `#80D99B` |

Use each filled action's matching text color. Verify actual foreground/background
combinations for hover, selected, error, and disabled states. Use the control
boundary color for input boundaries. Preserve labels and visual cues such as
underlines, markers, and dash patterns alongside color. Trip legend swatches use
the map's light backdrop so the path colors and patterns stay readable in both
themes. Self-contained HTML evidence packets mirror the screen colors and use
grayscale for print.

- Follow `prefers-color-scheme` without requiring an account preference.
- Fonts: `system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif`.
  Use system monospace for technical values such as checksums and short indexes
  in the workspace. See the public type rules below.
- Body: `1rem`, line height `1.5`. Type scale: `0.875rem`, `1rem`, `1.25rem`,
  `1.5rem`, `2rem`. Use weight `650` for page headings and `600` for section
  headings and buttons. Do not shrink important text to increase density.
- Spacing: `0.25`, `0.5`, `0.75`, `1`, `1.5`, `2`, `3`, `4rem`. Radii: `0.375rem`
  for controls, `0.75rem` for occasional grouped surfaces.
- Prefer grouping and fine dividers to nested cards. Reserve shadows for overlays;
  avoid glass effects, decorative gradients, and giant rounded panels.
- Use one locally served, licensed outline icon set. Label actions with text and
  hide decorative icons from assistive tools. Icon-only controls, including labels
  hidden at narrow widths, need accessible names and hover/focus tooltips. Tooltips
  must stay within the viewport, remain hoverable, dismiss with Escape, and never
  replace the accessible name. Retain native title tooltips without JavaScript.

Use the [approved gothic arch identity](docs/design/brand/pandect-arch/README.md)
from `ui/static/ui/brand/`: oxblood on light surfaces, ivory on dark. Preserve
proportions and clear space; lettering is artwork and needs no downloaded font.
Linked logos need the accessible name **Pandect** and a `44px` hit area. Use readable
system-font text in forced colors and the standalone arch on ivory for app icons.

## Marketing identity

Public pages introduce Pandect as an AI-enabled platform for investigations and
evidence analysis. Show the product and the records behind a finding. Use confident
typography, aligned columns, fine rules, and reviewed product illustrations.
Keep the arch identity prominent. Avoid surveillance imagery, fake terminal
output, decorative network graphs, and generic claims about discovering truth.

- Use the shared light and dark foundations above. The approved logo remains
  oxblood in light mode and ivory in dark mode; do not recolor its artwork.
- Use the locally served Hubot Sans at normal width and semibold weight for
  major public headings. Use JetBrains Mono Regular for marked source metadata
  such as filenames, page and row references, and timestamps. Disable code
  ligatures and allow long references to wrap. Use system sans serif for prose,
  quotations, navigation, and controls. Provide system sans and system monospace
  fallbacks for the local fonts.
- Build hierarchy with fine rules, grids, and open space. Use modest `0.25–0.5rem`
  corners and restrained background patterns. Do not use decorative motion,
  glass effects, or nested panels without a clear grouping purpose.
- Use reviewed illustrations of the product with fictional records. Give each
  screen a plain-language caption, accessible image description, and full-size
  link. Place source and citation actions beside the illustration. Keep recorded
  facts, missing details and optional external processing clear.
- Lead Home with a short product explanation, one main action for opening a
  worked example, and a reviewed view of the workspace. Keep the quoted evidence
  and its citation readable beside the illustration. Follow the hero with
  workplace and personal examples of equal prominence, then the evidence
  examples. On small screens, put the workspace view after the main action.
- Share the header, footer, heading treatment, and section rhythm across the
  public pages. Use Features, Examples, and Trust in the header alongside the
  account link. Link the footer to the task-based example library, practical
  guides, Trust, Roadmap, the self-hosting page, and the source repository.
  Open investigation guides with a fictional case and readable source excerpts,
  then show how to check the records and what the result leaves open.
- Introduce the regular case workflow before the Features catalogue. Keep its
  visible outcomes and setup requirements, with native disclosures for detail.
  Filters and links work without JavaScript. Label planned capabilities and
  identify optional services and their requirements beside current features.
- Reflow structured illustrations and multi-column content into document order on
  small screens. Keep essential labels and limitations readable at increased
  text sizes. Forced colors replace custom fills and patterns with system colors;
  selection and hierarchy must remain understandable without color.

See the [marketing guide](docs/marketing.md) for public routes and copy requirements.

## Layout and density

Investigator screens use case navigation, a compact record list, and a substantial
reader. These density requirements apply to the investigator workspace;
public pages follow the marketing identity above.

- At `80rem` and above, use a `12.5rem` sidebar with labeled links to case
  destinations. From `64rem` to `80rem`, keep the `7rem` rail for All cases,
  Case Tools, Evidence, Processing, and Account. Below `64rem`, use compact top navigation. Below `48rem`, stack fields and
  supporting metadata. Keep navigation labels visible at every width, wrapping
  the navigation onto its own row when needed.
- From `72rem` wide and `36rem` tall, selected evidence uses a fluid record list
  between `20rem` and `26rem` alongside a flexible reader. The list fills the
  workspace when no record is selected. Below either threshold, the collection
  and detail each use the workspace width and scroll with the document.
- Desktop evidence rows have a `3.5rem` minimum height and a readable title link
  covering the row. Align type, details, and date and time in the wide collection.
  Stack supporting fields under the title in narrow collections and split panes.
  Keep secondary actions in the detail page. Target 12 complete rows at
  `1440 × 900` and 14 at `1440 × 1024` with ordinary synthetic titles at default
  zoom. Never clip text or controls to meet counts.
- Keep headings, search, filters, and pagination compact. Avoid repeated case
  titles and timestamps. Use fluid gutters and let multi-column views and
  structured results use the available width. Keep reading passages around
  `65–70ch` and forms up to `42rem`.
- Name each pane accessibly. Independent scrolling needs visible scrollbars and
  keyboard access. At narrow widths/high zoom, use document scrolling and
  canonical detail pages.
- Give every item a real URL. Selection updates it; Back restores the previous
  selection, and returning to a list retains filters/page. Full-page navigation
  is the baseline; partial updates are optional.

## Accessibility

Target [WCAG 2.2 Level AA](https://www.w3.org/TR/WCAG22/); automated and keyboard
checks do not establish full compliance. Manual screen-reader testing and system
accessibility changes require an explicit user request and must not block handoff.

- Core tasks must work with a keyboard and without JavaScript. Use native forms
  and controls, landmarks, a skip link, one page heading, logical section headings,
  and an explicit current-navigation state.
- Maintain `4.5:1` text contrast (`3:1` for qualifying large text and essential
  control/state indicators). Convey status and selection beyond color.
- Provide `44 × 44` CSS-pixel hit areas for standalone controls and record links;
  inline prose links follow normal text layout. This Pandect target exceeds the
  WCAG AA minimum.
- Use a contrasting `3px` focus outline with `2px` offset, retained in forced
  colors. Sticky content must not obscure focus; focus order follows reading order.
- Support `320` CSS-pixel reflow, `200%` text resizing, and `400%` browser zoom.
  Wrap long names, addresses, URLs, and hashes or provide accessible reveal
  controls. Never truncate the only accessible record name.
- No task may require dragging, hovering, color recognition, or precise gestures.
  Support password managers, paste, and standard authentication autocomplete.
- Associate labels, help, and errors with fields. Failed submissions retain values
  and focus a linked error summary. Announce save/upload outcomes through status
  regions without announcing every progress tick or moving focus on updates.
- Honor forced colors and reduced motion. Keep transitions brief (normally
  `150ms` or less) and nonessential motion removable.
- Use a native dialog for short adds and edits that benefit from the surrounding
  record or list. Give it a name, initial focus, Escape, focus containment, and
  focus return. Keep uploads, multi-step reviews, approvals, and deletion on
  dedicated pages. Every dialog action has a working full-page form.

## Interaction and writing

| Pattern | Required behavior |
| --- | --- |
| Navigation | Stable case context and predictable Back. A task opened from a filtered collection should return to the same view and record after cancellation or completion. |
| Create/edit | Named fields and explicit Save/Cancel. |
| Read-only | Explain what the viewer can inspect. Show only actions allowed by their [case role](docs/cases.md). |
| Search/filter | Labeled controls, submit fallback, result count, clear action, filters in URL. |
| Empty/no results | Separate a new collection, an unsuccessful search, and invalid filters. Preserve entered criteria and offer a permitted next action. |
| Busy/success | Name the action, prevent repeat submission, and show when a decision awaits the investigator. Announce the outcome of background work and provide the next useful action. |
| Error/access removed | Explain failure and recovery without secrets/storage paths; stop revoked work and return to All cases. |
| Edit conflict | Preserve proposed values and require review of newer saved details. |
| Archive/delete | Explain retention or removal, identify the target/consequences, provide safe cancellation; mutate through POST. |

Use everyday actions: **Create case**, **Add evidence**, **Save changes**,
**Invite collaborator**, **Archive**, **Restore**, **Download original**. Routine
flows must not require knowledge of parsers, models, queues, or deployment settings.
Use exact dates and an explicit timezone where time matters; relative dates may
supplement an accessible exact value.

Keep guidance local and brief. Disclose optional detail/history; keep required
fields, next actions, and decision-critical context visible. Explain deletion,
external processing, and consequential uncertainty at the decision. Preserve
confirmations and source attribution without repeated warnings. Use concise
labels such as **AI suggestion** and **Partial coverage**.

## Evidence reader

- Keep the original and its complete, paginated findings list together. Place a
  **Findings (count)** jump near the title. Use
  **Info** for supporting metadata, saved notes, and history; **Edit details** and
  **Analyze evidence** for everyday actions. Keep secondary actions under **More**.
  Long originals need keyboard-accessible navigation.
- Give original text stronger desktop emphasis (`1.5rem` at wide sizes, `1rem` on
  narrow screens).
- Originals are read-only; changes create new evidence. Distinguish declared
  metadata, saved read-only investigator descriptions, and derived suggestions.
  Checksums establish integrity, not truth, file format, or identity.
- Keep a concise source line near the original, with full metadata/checksums in
  the supporting details. Shortened checksums need full inspection/copy access.
- Apply the [retention and deletion contract](docs/evidence.md#permanent-deletion)
  when presenting authorized actions and confirmation inventories.
- Provide a file picker alongside optional drag/drop, visible batch states, and
  individual recovery. Show processing only when the server actually processes.
- Follow [original capture rules](docs/evidence.md#investigator-workflow); offer
  document upload when exact file bytes matter. Never expose storage URLs or embed
  untrusted HTML, SVG, or documents as application content.

## Completion and design review

Walk through the task as a first-time user in each relevant case role. Check
empty and error states, recovery, and full-page fallbacks.

Inspect `1440 × 900`, `1440 × 1024`, `768 × 1024`, and `390 × 844`, plus `320px`
reflow and zoom. Verify keyboard/focus behavior, labels/status announcements,
light/dark contrast, reduced motion, and forced colors. Capture desktop/mobile
screenshots and compare density and alignment with the selected reference.
Report material limits separately from implementation status.

References: [Apple accessibility](https://developer.apple.com/design/human-interface-guidelines/accessibility),
[interface design tips](https://developer.apple.com/design/tips/), and
[WCAG target size](https://www.w3.org/WAI/WCAG22/Understanding/target-size-minimum.html).
