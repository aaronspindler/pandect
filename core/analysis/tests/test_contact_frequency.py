"""Offline qualification of review order. Each slip and answer key is invented."""

from collections import Counter, defaultdict
from itertools import combinations
from urllib.parse import urlsplit

from django.http import Http404
from django.test import TestCase, override_settings
from django.urls import reverse

from cases.models import CaseMembership
from cases.permissions import get_case_for_verified_user
from core.analysis.catalogue import identifier_queryset
from core.analysis.navigation import finding_url
from core.analysis.services import start_run
from core.analysis.worker import process_run
from core.evidence.queries import active_at_cutoff, scoped_evidence
from core.evidence.retention import set_evidence_archive
from core.models import AnalysisReview
from core.tests.testing import EvidenceViewTestMixin
from text.models import TextEvidence

DESK = "+12025550101"
DIRECT = "+12025550102"

# Phone, account label and unit. The filing key below is independent of all
# three and is never used to construct the candidate set or choose an order.
OFFICE = {
    "A": (DESK, "Harbour", "East"),
    "B": (DESK, "Harbour", "West"),
    "C": (DESK, "Mooring", "Pier"),
    "D": (DESK, "Gull", ""),
    "E": (DESK, "Ferry", "North"),
    "F": (DESK, "Buoy", "Dock"),
    "G": (DESK, "Signal", "Bay"),
    "H": (DESK, "Anchor", "South"),
    "I": (DIRECT, "Harbour", "Quay"),
    "J": ("+1 (202) 555-0102", "Harbour", "Quay"),
    "K": ("+12025550103", "Harbr", "Quay"),
    "L": ("", "Gull", "East"),
}
VISITS = {
    "A": (DESK, "Beacon", "Pier"),
    "B": (DESK, "Beacon", "Pier"),
    "C": (DESK, "Becon", "Pier"),
    "D": (DESK, "Beacon", ""),
    "E": (DESK, "Beacon", "Pier"),
    "F": (DIRECT, "Lake", "Home"),
    "G": (DIRECT, "Lake", "Home"),  # relatives, separate files
    "H": ("+12025550104", "Elm", "North"),
    "I": ("+12025550104", "Elm", "South"),  # reassigned line
    "J": ("+12025550105", "Buoy", "East"),
    "K": ("+12025550105", "Buoy", "West"),
    "L": ("", "Lkae", "Home"),
}
OFFICE_LINKS = {"IJ", "IK", "JK", "DL"}
VISIT_LINKS = {"".join(pair) for pair in combinations("ABCDE", 2)} | {"FL"}


def compare(user, case_id, selection):
    """Apply the two orders to the very same selected, active text slips."""
    case = get_case_for_verified_user(user.pk, case_id)
    selection = set(selection)
    originals = active_at_cutoff(scoped_evidence(case, "text"), "text", None).filter(
        pk__in=selection
    )
    hits = identifier_queryset(case, {}).filter(
        match_kind="phone",
        sources__case=case,
        sources__kind="text",
        sources__evidence_id__in=originals,
    )
    phones, digests = {}, {}
    citations = defaultdict(list)
    for pk, phone, digest, run, index in hits.values_list(
        "sources__evidence_id",
        "match_key",
        "match_digest",
        "result__run_id",
        "item_index",
    ):
        phones[pk] = phone
        digests[phone] = digest
        citations[pk].append(finding_url(case.pk, run, index))

    fields, copies = {}, defaultdict(list)
    fingerprints = {}
    original_counts = Counter()
    for note in originals:
        key, account, unit, raw = note.body.split("\n")
        # Only the fixture's same slip number AND exact bytes designate a reimport.
        assert fingerprints.setdefault(key, note.sha256) == note.sha256
        phone = phones.get(note.pk, "")
        assert bool(phone) == bool(raw)
        if phone:
            original_counts[phone] += 1
        fields[key] = {"phone": phone, "account": account, "unit": unit}
        url = reverse("core:evidence:detail", args=[case.pk, "text", note.pk])
        copies[key].append((url, citations[note.pk]))

    counts = Counter(
        (field, value)
        for record in fields.values()
        for field, value in record.items()
        if value
    )
    pairs = ["".join(pair) for pair in combinations(sorted(fields), 2)]
    candidates = {
        a + b: fields[a]["phone"]
        for a, b in pairs
        if fields[a]["phone"] and fields[a]["phone"] == fields[b]["phone"]
    }
    # The UI orders groups, not pairs. Expand each group in slip order for both
    # trials and keep the same tiebreaker. A missing phone never matches another.
    current = sorted(
        candidates,
        key=lambda k: (-original_counts[candidates[k]], digests[candidates[k]]),
    )
    rare = sorted(
        candidates,
        key=lambda k: (counts["phone", candidates[k]], digests[candidates[k]]),
    )
    return {
        "pairs": pairs,
        "current": current,
        "rare": rare,
        "fields": fields,
        "counts": counts,
        "sources": copies,
        "excluded": len(selection) - len(originals),
    }


def details(report, pair):
    a, b = (report["fields"][key] for key in pair)
    result = {}
    for field, left in a.items():
        right = b[field]
        state = "match" if left == right else "conflict"
        result[field] = (
            state if left and right else "missing",
            [(value, report["counts"].get((field, value))) for value in (left, right)],
            len(report["fields"]),
        )
    return result


@override_settings(PANDECT_AIRGAP=True)
class ContactFrequencyTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.login("viewer")
        self.list_url = reverse("core:analysis:connections", args=[self.case.pk])

    def retain(self, records, case=None):
        case = case or self.case
        notes = {}
        for key, (phone, account, unit) in records.items():
            note = TextEvidence.objects.create(
                case=case,
                uploaded_by=case.owner,
                title=f"Service slip {key}",
                body="\n".join((key, account, unit, phone)),
            )
            run, _ = start_run(
                case.owner, case.pk, "entities", [{"kind": "text", "id": str(note.pk)}]
            )
            process_run(run.pk)
            run.refresh_from_db()
            self.assertIn(run.status, {"complete", "empty"})
            notes[key] = note.pk
        return notes

    def trial(self, records, expected, blocked, sizes, false_leads):
        ids = self.retain(records)
        report = compare(self.users["viewer"], self.case.pk, ids.values())
        self.assertEqual(len(report["pairs"]), 66)
        self.assertTrue(expected.issubset(report["pairs"]))
        self.assertCountEqual(report["current"], report["rare"])
        groups = self.client.get(self.list_url, {"identifier_type": "phone"}).context[
            "groups"
        ]
        self.assertEqual([g["original_count"] for g in groups], sizes)
        self.assertEqual(
            list(
                dict.fromkeys(
                    report["fields"][a]["phone"] for a, b in report["current"]
                )
            ),
            [g["value"] for g in groups],
        )
        for order, false_count in zip(("current", "rare"), false_leads, strict=True):
            queue = report[order]
            self.assertEqual(expected.difference(queue), blocked)
            self.assertEqual(len(set(queue[:10]) - expected), false_count)
        return report

    def test_office_direct_line_moves_ahead_of_shared_reception(self):
        report = self.trial(OFFICE, OFFICE_LINKS, {"IK", "JK", "DL"}, [8, 2], (10, 9))
        self.assertEqual(len(report["current"]), 29)
        self.assertEqual(report["current"][-1], "IJ")
        self.assertEqual(report["rare"][0], "IJ")
        self.assertEqual(details(report, "AB")["phone"], ("match", [(DESK, 8)] * 2, 12))
        self.assertEqual(
            details(report, "AB")["unit"], ("conflict", [("East", 2), ("West", 1)], 12)
        )
        self.assertEqual(
            details(report, "IJ")["phone"], ("match", [(DIRECT, 2)] * 2, 12)
        )
        self.assertEqual(
            details(report, "IJ")["account"], details(report, "AB")["account"]
        )
        self.assertEqual(
            details(report, "DL")["unit"], ("missing", [("", None), ("East", 2)], 12)
        )
        self.assertEqual(details(report, "IK")["account"][0], "conflict")
        for key in "IJ":
            ((url, (finding,)),) = report["sources"][key]
            self.assertContains(self.client.get(url), OFFICE[key][0])
            self.assertContains(self.client.get(finding), OFFICE[key][0])

    def test_family_and_reassignment_outrank_repeat_visits(self):
        report = self.trial(VISITS, VISIT_LINKS, {"FL"}, [5, 2, 2, 2], (0, 3))
        self.assertEqual(len(report["rare"]), 13)
        self.assertEqual(set(report["rare"][:3]), {"FG", "HI", "JK"})
        self.assertTrue(
            all(row[0] == "match" for row in details(report, "FG").values())
        )
        self.assertEqual(details(report, "HI")["unit"][0], "conflict")
        self.assertEqual(details(report, "FL")["phone"][0], "missing")
        # A second acquisition must not break the three-way frequency tie.
        key = report["rare"][2][0]
        self.retain({key: VISITS[key]})
        ids = scoped_evidence(self.case, "text").values_list("pk", flat=True)
        copied = compare(self.users["viewer"], self.case.pk, ids)
        self.assertEqual(copied["rare"], report["rare"])

    def test_selection_copies_archive_and_foreign_records(self):
        viewer = self.users["viewer"]
        slips = self.retain({key: OFFICE[key] for key in "ABCIJ"})
        selection = list(slips.values())
        initial = compare(viewer, self.case.pk, selection)
        self.assertEqual(initial["current"], ["AB", "AC", "BC", "IJ"])
        self.assertEqual(initial["rare"], ["IJ", "AB", "AC", "BC"])

        selection.extend(self.retain({"I": OFFICE["I"]})["I"] for _ in range(2))
        copied = compare(viewer, self.case.pk, selection)
        self.assertEqual(copied["current"][0], "IJ")
        self.assertEqual(copied["rare"], initial["rare"])
        self.assertEqual(details(copied, "IJ"), details(initial, "IJ"))
        self.assertEqual(len(copied["sources"]["I"]), 3)
        for url, (finding,) in copied["sources"]["I"]:
            self.assertContains(self.client.get(url), DIRECT)
            self.assertContains(self.client.get(finding), DIRECT)

        # Another selected case owned by a different user, and an unselected
        # slip in this case, must not affect either order.
        CaseMembership.objects.create(case=self.other_case, user=viewer, role="viewer")
        foreign = self.retain({"X": OFFICE["I"]}, self.other_case)
        self.retain({"Y": OFFICE["A"]})
        selection.append(foreign["X"])
        isolated = compare(viewer, self.case.pk, selection)
        self.assertEqual(isolated["excluded"], 1)
        for key in ("current", "rare", "fields", "counts"):
            self.assertEqual(isolated[key], copied[key])
        args = (self.users["owner"], self.case.pk, "text", slips["J"])
        set_evidence_archive(*args, archived=True)
        changed = compare(viewer, self.case.pk, selection)
        self.assertEqual(changed["excluded"], 2)
        self.assertEqual(changed["rare"], ["AB", "AC", "BC"])
        self.assertEqual(details(changed, "AB")["phone"], ("match", [(DESK, 3)] * 2, 4))
        self.assertNotIn("J", changed["sources"])
        set_evidence_archive(*args, archived=False)
        self.assertEqual(
            compare(viewer, self.case.pk, selection)["rare"], initial["rare"]
        )

    def test_order_neither_uses_nor_changes_reviews_and_access_is_rechecked(self):
        self.person.phone_number = DIRECT
        self.person.save()
        ids = self.retain({key: OFFICE[key] for key in "ABCIJ"}).values()
        editor = self.users["editor"]
        before = compare(editor, self.case.pk, ids)
        groups = self.client.get(self.list_url, {"identifier_type": "phone"}).context[
            "groups"
        ]
        url = next(g["url"] for g in groups if g["value"] == DIRECT)
        decisions = [
            ("editor", "accepted"),
            ("owner", "rejected"),
            ("editor", "unresolved"),
        ]
        for role, decision in decisions:
            self.login(role)
            row = self.client.get(url).context["rows"][0]
            action = reverse(
                "core:analysis:identifier_review", args=[self.case.pk, row["id"]]
            )
            response = self.client.post(
                f"{action}?{urlsplit(url).query}",
                {"decision": decision, "revision": row["links"][0]["revision"]},
            )
            self.assertEqual(response.status_code, 302)
            self.assertEqual(compare(editor, self.case.pk, ids)["rare"], before["rare"])
        self.assertEqual(
            list(
                AnalysisReview.objects.order_by("created_at").values_list(
                    "reviewed_by__username", "decision"
                )
            ),
            decisions,
        )
        CaseMembership.objects.filter(case=self.case, user=editor).delete()
        with self.assertRaises(Http404):
            compare(editor, self.case.pk, ids)
        self.assertEqual(self.client.get(url).status_code, 404)
        ((original, (finding,)),) = before["sources"]["I"]
        for link in (original, finding):
            self.assertEqual(self.client.get(link).status_code, 404)
