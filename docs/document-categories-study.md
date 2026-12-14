# Finding the invoice in a mixed PDF

**Defer [document categories #121](https://github.com/aaronspindler/pandect/issues/121).**
Which page bills for a job with a known reference? Across 12 synthetic
lookups, prioritizing invoice labels took an expected 26.5 page inspections.
Counting the same terms took 24. Filtering by label hid 4 of 10 bills.

When [Case Search](cloudflare-search.md) is enabled, try the reference and
billing terms. Check the passage against the [original page](original-previews.md#documents).
A reply, statement or example may mention the bill. A ranked search can miss it.

## Review cost

Keep all four pages matching each reference. Read through the first bill or
all four if absent. Sort by decreasing priority, breaking ties by input order.
Average over all 24 input orders per lookup and sum across lookups.
Every ordering recovered all ten bills.

| Priority | 10 bills | 2 absent | Total |
| --- | ---: | ---: | ---: |
| Reference alone | 25 | 8 | 33 |
| Word `invoice` present | 22.5 | 8 | 30.5 |
| Count of distinct billing terms | 16 | 8 | 24 |
| Invoice label present | 18.5 | 8 | 26.5 |
| Invoice label, then term count | 16 | 8 | 24 |

A separate decision per invoice suggestion seen would add an expected
10.5 decisions in label order or 10 with term counts breaking ties. The
local simulation excludes query preparation. It measures neither hosted
hybrid ranking nor investigator time.

The rule flagged 6/10 bills and 6/38 other pages. It missed R05–R08.
In R05 it flagged “No invoice due here” and missed “Invoice repair $5”.
R07 also had a misleading hit, so counting files would hide two misses.
R06 was too short and R08 used different wording. The draft in R11 was
a false lead on one of the two jobs without a bill.

## Reproduce the comparison

Generate one four-page PDF per row with [pdf_bytes](../document/tests/test_analysis.py).
Prefix every page with its reference and a space. Page 1 reads
`Dear Jo invoice? Regards` for odd rows and `Dear Jo notes? Regards` for even
rows. Page 2 reads `Statement balance $7`, except every third row reads
`Statement invoice balance`. Only page 4 of R01–R10 is a bill by construction.

| Reference | Page 3 | Page 4 |
| --- | --- | --- |
| R01 | Invoice help desk | Invoice amount due $9 |
| R02 | Sample invoice total $0 | Invoice total $7 |
| R03 | Dear Jo invoice due? Reply | Bill to Jo due $3 |
| R04 | Statement balance due $9 | Bill to Jo total $4 |
| R05 | No invoice due here | Invoice repair $5 |
| R06 | Terms apply to invoices | Invoice $6 |
| R07 | Invoice total example $8 | Bill for repair $7 |
| R08 | Balance due on account | Repair bill due $8 |
| R09 | Receipt paid $9 | Invoice due $9 |
| R10 | Sample bill to Jo total | Invoice to Jo total due $10 |
| R11 | Draft invoice total $9 | Refund issued $9 |
| R12 | Estimate total $9 | Job cancelled |

Run [native text extraction](analysis-extraction.md#other-extraction-anchors)
([#69](https://github.com/aaronspindler/pandect/issues/69), v3, pypdf 7.3.1).
All 48 strings, page numbers and original checksums matched. Two controls
outside this count returned no text or labels. Coverage was partial for
`pdf_bytes(None)` and the parser rejected bytes `FF FE` as unsupported.

Match whole words and phrases case-insensitively. Count distinct terms from
`invoice`, `bill to`, `due`, `total`. The local rule `page-cues-v1` requires
at least four whitespace-separated tokens including the reference. Keep each
matching passage and page with every applicable suggestion.

- Invoice requires `invoice` or `bill to` together with `due` or `total`.
- Statement requires `statement` and `balance`.
- Correspondence requires `dear` and either `regards` or `reply`.

There were 13 statement and 13 correspondence suggestions. R03 page 3 matched
both correspondence and invoice. Eleven pages had no label. Only invoice
retrieval was scored. These short English examples establish no field accuracy.

## When to reconsider

If this task recurs, test optional ordering against current search on
authorized, independently labelled mixed documents. Require less total
time including review decisions and no additional missed sections. Include
partial pages, long layouts, absent bills and misleading references. Test OCR
separately. Keep unlabelled pages reachable.

Follow [#61](https://github.com/aaronspindler/pandect/issues/61) and
[retained processing](analysis.md#retained-processing). Recheck case access
and bind each suggestion to its exact extraction, source passage, level and
method version. Keep attributed review decisions separate. Labels must leave
originals and evidence types unchanged. They establish neither authenticity
nor payment.
