# Interface review coverage

Choose meaningful states for each affected screen family and follow the
[design review](../DESIGN.md#completion-and-design-review). Use the executable
[browser checks](validation.md#browser-checks) with synthetic cases.

## Coverage catalogue

| Screen family | Journeys and states to review |
| --- | --- |
| Shared navigation and search | All cases, Case overview, Evidence, Processing, Menu and Account. Check every destination at both widths, theme switching, filtered and empty results, keyboard return, and access loss. |
| Cases and collaboration | Creation, rename conflicts, invitation delivery and recovery, role changes, [digest](cases.md#weekly-case-digests) consent and retry, source return, opt-out, and the case deletion inventory. |
| [Follow-ups](cases.md#follow-ups) | Select two originals, confirm a gap, change assignment, review completion evidence, return to the citation and inspect history after access changes. |
| [Case transfer](cases.md#transfer-a-case) | Export inventory, recovery code, resumable upload, verification, import receipt and access to the new case. |
| Evidence intake and reading | File and manual entry, request activity warning, archived records, source metadata, originals, [WARC record selection and integrity](original-previews.md#inspect-a-warc-response), [supplied Assemblyline reports](original-previews.md#review-a-supplied-assemblyline-report), validation and retries, and evidence deletion. |
| [Images and recordings](original-previews.md) | Gallery return, image zoom, unavailable previews, waveform preparation, transcript versions, markers and playback at a cited interval. |
| [Evidence packets](evidence.md#evidence-packets) | Pending and selected originals, filters, source changes, private term checks, reordered exhibits and offline download. Compare an [issued brief and its schedules](evidence.md#exhibit-schedules) after redaction and access changes. Check issued reviews, partial history, later evidence, original links and access loss in the [review comparison](evidence.md#reconstruct-a-review). |
| Findings, analysis and Processing | Source and method selection, service settings and destinations, queued work and recovery, [quoted passages](analysis-communications.md#compare-passages), saved findings, report totals and citation round trips. |
| [Graph handoffs](analysis.md#graph-handoffs) | Compare findings, inspect references and held counts, save and download a version, then compare it after a correction or loss of access. |
| [Evidence chat](analysis.md#evidence-chat) | Question scope, pending and failed replies, cited originals, saved chats and read-only access with services off. |
| Important items | Mark evidence and findings, add and inspect dated notes, remove a mark, and return from the saved source to the appropriate list page. See [Important items](cases.md#important-items). |
| People, vehicles, maps and chronology | Entity forms and linked records, protected deletion, trip preparation, map and date filters, place editing, and source navigation. |
| Conversations, calls and imports | Exact message and call source links, [reply excerpts](analysis-communications.md#compare-a-reply-excerpt), saved sessions, attachments, timezone and participant or vehicle interpretation, import review, and stopped work. Check [local SMS estimates](evidence.md#estimate-sms-cost), batch totals, sender changes, manual limits and clearing on exit. |
| [Request activity](request-activity.md) | Superuser access, filtered history, body availability and capture warnings. |
| Accounts, public and operator screens | Sign-in and sign-out, verification and recovery, public capability pages, permission errors, unavailable content, and scoped Django admin. |

Review the relevant no-JavaScript and keyboard paths, narrow layouts, access
roles, validation errors, and recovery. Provider-dependent journeys use the
documented synthetic or mocked configuration for routine checks.

## Dated reviews

The [November interface reviews](archive/interface-review-2026-11.md) record
prior captures, test results and limits, including the
[26 November workspace review](archive/interface-review-2026-11.md#workspace-review-26-november-2026).
