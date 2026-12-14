# Translation and source alignment

**Defer language identification and translation** for
[#115](https://github.com/aaronspindler/pandect/issues/115) under
[#61](https://github.com/aaronspindler/pandect/issues/61). An investigator
checking whether someone said they would come tonight could follow an exact
citation and still read the opposite answer. No required language pair or
bilingual review set was available to measure accuracy or time saved.

## Reproducing the check

Use the [PostgreSQL test setup](validation.md#local-checks) and the
[recording fixtures](../audio/tests/test_reader.py) to save a partial
[transcript](https://github.com/aaronspindler/pandect/issues/75) with unknown
speakers. This fictional French-to-English example used scripted suggestions
without speech recognition or live inference.

| Seconds | Saved text | Qualification |
| --- | --- | --- |
| 0–3 | Tu viens au café ce soir ? | Question |
| 3–6 | Je ne viens pas ce soir. | Denial |
| 6–7 | *Empty* | Unresolved gap |
| 7–10 | Demain, maybe. Pas sûr. | Language switch and uncertain speech |
| 10–12 | OK. OK. | Repeated wording and coarse timing |

[Resolve that version](../core/analysis/source_resolution.py) and check
[quotation ranges](../core/analysis/sources.py). All six fragments (`café`,
`ne viens pas`, `Demain`, `maybe`, `Pas sûr.` and the second `OK.`) mapped to
their expected cues. For example, `maybe` occupies Unicode positions 8 through
12 within its cue, counting from zero. Timing covers the full 7–10 seconds.

Mock [Suggest claims and commitments](../text/analysis/ai.py) with two
misleading `plan` items marked `reported`. Quote the denial and the mixed-language
reply in full.
The [reader](original-previews.md#review-a-recording) showed both suggestions
in **Key moments**. “I am coming tonight” reversed the denial. “I will come
tomorrow” omitted “maybe” and “Pas sûr.” The check finished as `complete`
despite the partial transcript and uncited cues.

Save a newer version with `Je viens ce soir.` at 3–6 seconds. Rerun against
the older version with three suggestions. The check rejected the newer wording
and `OK.` without an offset. It retained “I am not coming tonight.” with the
exact denial. The `partial` result linked back to the older cue.

A simulated timeout published nothing. A [retry](../core/analysis/retries.py)
kept the selected version. Repeating the same submission reused the retry.
Air-gap mode blocked retries. A changed route required fresh review. A revoked
viewer and an unrelated user could neither read nor download the saved result.

## Before enabling translation

Have speakers of both languages independently review representative authorized
text for one required pair. Compare review time and corrections with and without
assistance. Count wrong meanings, reversed negation, missed switches, omissions
and unwarranted certainty separately from link errors. Check abstention on
short replies, slang and ambiguous or unknown languages. Demonstrate less
review work without hiding errors or gaps before considering direct audio.

Keep each translation beside its exact source as a labelled derivative. Record
target language, method, version, omitted or untranslated spans and uncertainty
about language, speaker and timing. [Writing profiles](analysis-communications.md#descriptive-writing-profiles)
excluded a sample marked **Translated** but admitted the same unmarked text.
Exclude derivatives from original writing samples and keep both versions
separate in [later comparisons](https://github.com/aaronspindler/pandect/issues/234).
