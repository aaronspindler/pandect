"""Present retained measurements and original passages for the CLI and case reader."""

from urllib.parse import urlsplit

from core.evidence.citation_navigation import citation_link

METHOD_LABELS = {
    "char_cosine": "Character 4-gram cosine",
    "ppm_a_to_b": "PPM A predicting B (bits/character)",
    "ppm_b_to_a": "PPM B predicting A (bits/character)",
    "ppm_mean": "Mean PPM cross-entropy",
    "ppm_difference": "Directional PPM difference",
    "style_distance": "Style distance",
    "embedding_cosine": "Style embedding cosine",
}


def score_lines(scores, *, measurements=None):
    lines = []
    for key, value in scores.items():
        formatted = f"{value:.4f}" if value is not None else "insufficient evidence"
        line = f"{METHOD_LABELS[key]} · {formatted}"
        if measurements and len(measurements["document_pairs"]) > 1:
            if "group_coverage" in measurements:
                line += (
                    f" ({measurements['group_coverage'][key]}/"
                    f"{measurements['group_pair_count']} source-group pairs)"
                )
            else:
                line += (
                    f" ({measurements['coverage'][key]}/"
                    f"{len(measurements['document_pairs'])} document pairs)"
                )
        lines.append(line)
    return lines


def _sections(linguistics):
    by_key = {row["feature"]: row for row in linguistics["findings"]}
    groups = linguistics.get("observation_groups")
    if groups is None:  # Retained comparisons made before grouped citations.
        groups = [
            {"features": [k], "relevance": r["relevance"]} for k, r in by_key.items()
        ]
    sections = []
    for relevance, title in (
        ("match", "Similar usage"),
        ("difference", "Different usage"),
    ):
        observations = []
        for group in groups:
            if group["relevance"] == relevance:
                first, *related = (by_key[k] for k in group["features"])
                overlap = " and ".join(
                    "A" if side == "left" else "B"
                    for side in group.get("shared_citation_sides", [])
                )
                observations.append(
                    {"first": first, "related": related, "overlap": overlap}
                )
        sections.append({"title": title, "groups": observations})
    return sections


def _examples(side):
    return side.get("examples", [side["example"]] if side.get("example") else [])


def _omission_summary(measurements, title_for=None):
    """Name the largest measurable change per method and any loss of coverage."""

    def group_label(omission):
        sample = "A" if omission["side"] == "left" else "B"
        ids = omission["document_ids"]
        titles = [title_for(k) for k in ids] if title_for else ids
        return f"sample {sample} group containing {', '.join(titles)}"

    sensitivity = measurements.get("sensitivity", {})
    result = []
    for key, bounds in sensitivity.get("ranges", {}).items():
        full = measurements["scores"][key]
        omissions = sensitivity["omissions"]
        if not omissions or full is None:
            continue
        measured = [o for o in omissions if o["scores"][key] is not None]
        most = max(measured, key=lambda o: abs(o["scores"][key] - full), default=None)
        result.append(
            {
                **bounds,
                "label": METHOD_LABELS[key],
                "full": full,
                "largest_change": group_label(most)
                if most and most["scores"][key] != full
                else None,
                "unmeasurable_groups": [
                    group_label(o) for o in omissions if o["scores"][key] is None
                ],
            }
        )
    return result


def human_report(result):
    lines = ["Pairwise authorship comparison"]
    for label, side in (("A", result["left"]), ("B", result["right"])):
        n = len(side["documents"])
        lines.append(
            f"{label} · {n} document{'s' if n != 1 else ''}, "
            f"{side['words']} usable words"
        )
        if side["words"] != side["source_group_words"]:
            lines.append(
                f"  {side['source_group_words']} words counting the longest "
                "text per source group."
            )
    if result["probability"] is None:
        lines.append(f"Same-author probability unavailable. {result['reason']}")
    else:
        lines.append(
            f"Calibrated same-author probability · {result['probability']:.3f}"
        )
    if result.get("calibration_base_rate") is not None:
        lines.append(
            f"Calibration · {result['calibration_population']}, "
            f"same-author base rate {result['calibration_base_rate']:.3f}"
        )
    if result.get("prior_assumption"):
        lines.append(
            f"Requested base rate · {result['applied_base_rate']:.3f}. "
            f"Odds multiplier · {result['prior_odds_multiplier']:.4f}. "
            f"{result['prior_assumption']}"
        )
    for section in _sections(result["linguistics"]):
        lines.append(section["title"])
        if not section["groups"]:
            lines.append("  No comparable observations.")
            continue
        group = section["groups"][0]
        finding = group["first"]
        lines.append(f"  {finding['label']} ({finding['denominator_label']})")
        for label, key in (("A", "left"), ("B", "right")):
            side = finding[key]
            lines.append(
                f"  {label} {side['count']}/{side['denominator']} · "
                f"{side['documents_with_feature']}/{side['documents_examined']} "
                "documents · "
                f"{side['distinct_source_groups_with_feature']}/"
                f"{side['source_groups_with_opportunity']} source groups "
                "with opportunities"
            )
            for ex in _examples(side):
                lines.append(
                    f"    {ex.get('before', '')}【{ex['text']}】{ex.get('after', '')} "
                    f"[{ex['document_id']} {ex['start']}–{ex['end']}]"
                )
        if group["related"]:
            lines.append(
                f"  Overlapping citations ({group['overlap']}) also illustrate "
                + ", ".join(r["label"] for r in group["related"])
                + "."
            )
        lines.append(
            f"  {finding['distinctiveness']}"
            + (" Sparse observation." if finding["sparse"] else "")
        )
    cautions = result["linguistics"]["cautions"]
    copies = [c for c in cautions if c["code"] == "shared_wording"]
    lines.extend(c["detail"] for c in cautions if c["code"] != "shared_wording")
    if copies:
        lines.append(copies[0]["detail"])
        if len(copies) > 1:
            lines.append(
                f"{len(copies)} document pairs share wording or an original. "
                "See the JSON for every pair."
            )
    lines.append(
        "These observations explain the style measurement. Other writers can "
        "share them."
    )
    m = result["measurements"]
    lines.extend(score_lines(m["scores"], measurements=m))
    if "group_pair_count" in m and len(m["document_pairs"]) > 1:
        lines.append(
            f"{m['group_pair_count']} source-group pairs across "
            f"{len(m['document_pairs'])} document pairs."
        )
    for side, docs in m.get("character_coverage", {}).items():
        for doc in docs:
            lines.append(
                f"  {'A' if side == 'left' else 'B'} · {doc['document_id']} · "
                f"{doc['matched']}/{doc['total']} character 4-grams in vocabulary"
            )
    for row in _omission_summary(m):
        detail = (
            f"{row['min']:.4f}–{row['max']:.4f}"
            if row["measured"]
            else "insufficient evidence"
        )
        if row["largest_change"]:
            detail += f", greatest change omitting {row['largest_change']}"
        for group in row["unmeasurable_groups"]:
            detail += f", unavailable after omitting {group}"
        lines.append(f"  Omit one group · {row['label']} · {detail}")
    model = m["character_model"]
    lines.append(
        f"Character training corpus · {model['corpus']} "
        f"({model['training_documents']} documents)"
    )
    lines.append(f"Method version · {result['version']}")
    return "\n".join(lines)


def case_report(result, sources, origin, *, targets=None, case_id=None):
    """Resolve excerpt offsets against the precise case text used for scoring."""
    if targets is None:
        targets = {
            s.id: {
                "title": s.item.title,
                "text": s.text,
                "url": s.original_url,
                "offset": 0,
                "highlight": True,
            }
            for s in sources
        }
        case_id = sources[0].item.case_id if sources else None
    originals = {}
    anchors = {}

    def document(key):
        if key not in originals:
            target = targets.get(key)
            url = target["url"] if target else ""
            originals[key] = {
                "title": target["title"] if target else "Source unavailable",
                "url": citation_link(url, origin, case_id, "Back to writing comparison")
                if url
                else ("#ranked-paste" if target and key == "paste" else ""),
            }
        return originals[key]

    def example(ex):
        if not ex:
            return None
        key, start, end = ex["document_id"], ex["start"], ex["end"]
        anchor = (key, start, end)
        if anchor not in anchors:
            target = targets.get(key)
            url = ""
            if (
                target
                and 0 <= start < end <= len(target["text"])
                and target["text"][start:end] == ex["text"]
            ):
                url = target["url"]
                if key == "paste" and not url:
                    url = f"?sample_passage={start}-{end}#cited-passage"
                elif url:
                    if target["highlight"]:
                        offset = target["offset"]
                        url = (
                            urlsplit(url)
                            ._replace(
                                query=f"passage={start + offset}-{end + offset}",
                                fragment="cited-passage",
                            )
                            .geturl()
                        )
                    url = citation_link(
                        url, origin, case_id, "Back to writing comparison"
                    )
            anchors[anchor] = {"title": document(key)["title"], "url": url}
        return ex | anchors[anchor]

    ling = result["linguistics"]
    copies = []
    cautions = []
    for c in ling["cautions"]:
        if c.get("document_ids") and c.get("description"):
            copies.append(c | {"sources": [document(k) for k in c["document_ids"]]})
        else:
            cautions.append(c)
    findings = []
    for row in ling["findings"]:
        sides = {
            s: row[s] | {"examples": [example(e) for e in _examples(row[s])]}
            for s in ("left", "right")
        }
        findings.append(row | sides)
    m = result["measurements"]
    sides = {
        s: result[s]
        | {"documents": [d | document(d["id"]) for d in result[s]["documents"]]}
        for s in ("left", "right")
    }
    coverage = [
        doc | document(doc["document_id"]) | {"sample": label}
        for s, label in (("left", "A"), ("right", "B"))
        for doc in m.get("character_coverage", {}).get(s, [])
    ]
    omissions = _omission_summary(m, lambda key: document(key)["title"])
    pairs = [
        {
            **p,
            "left": document(p["a"]),
            "right": document(p["b"]),
            "lines": score_lines(p["scores"]),
        }
        for p in m["document_pairs"]
    ]
    return (
        result
        | sides
        | {
            "sections": _sections(ling | {"findings": findings}),
            "cautions": cautions,
            "copies": copies,
            "score_lines": score_lines(m["scores"], measurements=m),
            "coverage": coverage,
            "omissions": omissions,
            "pairs": pairs,
        }
    )
