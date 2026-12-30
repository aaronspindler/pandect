"""Qualify one generated GPS-bearing MP4, with no production decoder or publication."""

import re
from hashlib import sha256
from unittest.mock import patch

from django.core.exceptions import PermissionDenied
from django.core.files.base import ContentFile
from django.http import Http404
from django.test import SimpleTestCase, TestCase, override_settings

from cases.models import CaseMembership
from cases.permissions import get_case_for_verified_user
from core.analysis.errors import AnalysisError
from core.analysis.sources import Source
from core.evidence.queries import get_evidence
from core.evidence.retention import set_evidence_archive
from core.parsers import read_source
from core.tests.testing import EvidenceViewTestMixin
from document.models import DocumentEvidence
from geo.tests.dashcam_reader import FILE_LIMIT
from geo.tests.dashcam_study import (
    CUES,
    PROPOSED_SECONDS,
    PTS,
    TRACK,
    align,
    decode,
    movie,
    recording,
    review,
)


class ClipTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.video = movie()
        cls.raw = recording(cls.video)
        cls.result = decode(cls.raw)

    def test_packet_times_visible_counters_and_raw_observations(self):
        result = self.result
        self.assertEqual(result["sha256"], sha256(self.raw).hexdigest())
        self.assertEqual((result["stream"], result["time_base"]), (0, "1/1000"))
        frames = result["frames"]
        self.assertEqual([f["pts"] for f in frames], list(PTS))
        self.assertEqual([f["end"] for f in frames], [*PTS[1:], 7000])
        self.assertEqual([f["tag"] for f in frames], list(range(1, 18)))
        self.assertEqual(len({f["rgb_sha256"] for f in frames}), 17)
        self.assertEqual(len(result["points"]), 6)
        for point, (second, status) in zip(result["points"], TRACK, strict=True):
            self.assertEqual(
                point["raw"].encode(), self.raw[point["start"] : point["stop"]]
            )
            self.assertEqual(point["utc"], f"2026-02-09T12:00:0{second}+00:00")
            self.assertEqual(point["device_ms"], 1770638407000 + second * 1000)
            self.assertEqual(point["fix"], status)
            self.assertEqual(point["precision_ms"], 1000)
            if status == "A":
                self.assertAlmostEqual(point["lat"], 0.10 + 0.00001 * second)
                self.assertAlmostEqual(point["lon"], -0.1002 + 0.00002 * second)
            else:
                self.assertIsNone(point["lat"])
                self.assertIsNone(point["lon"])

    def test_reopen_one_second_and_compare_all_intervals_to_the_known_sequence(self):
        rows = align(self.result, CUES, PROPOSED_SECONDS)
        selected = rows[1]
        self.assertEqual((selected["begin"], selected["end"]), (1000, 2000))
        self.assertEqual(
            [[f["tag"] for f in row.get("frames", [])] for row in rows],
            [[1, 2, 3, 4], [4, 5, 6, 7], [8, 9, 10], [], [], [15, 16, 17]],
        )
        self.assertEqual(rows[3]["reason"], "Video coverage gap")
        self.assertEqual(rows[4]["reason"], "Void fix")
        self.assertNotIn("2026-02-09T12:00:03+00:00", [row["utc"] for row in rows])
        # The 17/7 fps average puts a different set of frames in this window.
        guessed = [
            i + 1
            for i in range(17)
            if i * 7000 / 17 < 2000 and (i + 1) * 7000 / 17 > 1000
        ]
        self.assertEqual(guessed, [3, 4, 5])
        errors = [abs(t - i * 7000 / 17) for i, t in enumerate(PTS)]
        self.assertEqual(sum(e > 0 for e in errors), 16)
        self.assertEqual(round(max(errors)), 1118)
        again = align(decode(self.raw), CUES, PROPOSED_SECONDS)
        self.assertEqual(again, rows)

    def test_bad_cues_conflicting_offsets_resets_and_drift_stay_unresolved(self):
        for cues, proposal in [
            (CUES[:1], 7),
            (CUES, None),
            (CUES, 6),
            (CUES, 0),
            ((CUES[0], (6, 6000, "12:00:14 UTC")), 7),
            ((CUES[0], (6, 6000, "12:00:13")), 7),
            ((CUES[0], (6, 5680, "12:00:13 UTC")), 7),
            ((CUES[0], (6, 5999, "12:00:13 UTC")), 7),
        ]:
            with self.subTest(cues=cues, proposal=proposal):
                self.assertIsNone(align(self.result, cues, proposal))
        for change in ({"device_ms": 0}, {"utc": "2026-02-09T12:00:00+00:00"}):
            points = self.result["points"].copy()
            points[2] = points[2] | change
            self.assertIsNone(align(self.result | {"points": points}, CUES, 7))
        invalid = decode(recording(self.video, ((0, "V"), *TRACK[1:])))
        self.assertIsNone(align(invalid, CUES, 7))

    def test_damaged_unsupported_and_excess_inputs(self):
        gps_box = self.raw[len(self.video) :]
        for reason, bad in {
            "no track": self.video,
            "duplicate": self.raw + gps_box,
            "cut off": self.raw[:-1],
            "bad box length": self.video + bytes(4) + gps_box[4:],
            "other model": self.raw.replace(b"DR900X", b"DR000Y"),
            "checksum": self.raw.replace(b"120001,A,", b"120009,A,"),
            "bad latitude": self.raw.replace(b"0006.0000,N", b"0060.0000,N"),
            "invalid day": self.raw.replace(b"090226", b"900226"),
            "bytes": self.raw.ljust(FILE_LIMIT + 1),
            "points": recording(self.video, TRACK * 2),
            "frames": recording(movie(tuple(range(0, 2500, 100)), end=2500)),
            "duration": recording(movie(end=8100)),
        }.items():
            with (
                self.subTest(reason=reason),
                self.assertRaises(AnalysisError) as caught,
            ):
                decode(bad)
            self.assertEqual(caught.exception.code, "malformed_input")

    def test_offline_links_do_not_interpolate_the_unavailable_rows(self):
        page = review()
        self.assertNotRegex(page, r"https?://|<script|<video")
        self.assertIn("Tiles off", page)
        self.assertIn("Frame 4 · [900, 1130)", page)
        self.assertNotIn('id="position-5"', page)
        for link in re.findall(r'href="#([^"]+)"', page):
            self.assertEqual(page.count(f'id="{link}"'), 1)
        for row in (4, 5):
            section = page.split(f'id="interval-{row}"')[1].split("</section>")[0]
            self.assertIn("No frames assigned", section)
            self.assertNotIn("<img", section)


@override_settings(PANDECT_AIRGAP=True)
class ClipScopeTests(EvidenceViewTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.raw = recording(movie())
        self.item = DocumentEvidence.objects.create(
            case=self.case,
            uploaded_by=self.case.owner,
            title="Generated test lane",
            file=ContentFile(self.raw, name="test-lane.mp4"),
        )

    def inspect(self, role, *, scope=None, interrupt=False, after=None):
        def current():
            case = get_case_for_verified_user(
                self.users[role].pk, (scope or self.case).pk, edit=True
            )
            item = get_evidence(case, "document", self.item.pk)
            if item.is_archived:
                raise Http404
            return Source(str(item.pk), "document", item)

        raw, digest = read_source(current(), maximum=FILE_LIMIT)
        result = decode(raw, interrupt=interrupt)
        if after:
            after()
        _, rechecked = read_source(current(), maximum=FILE_LIMIT)
        if not digest == result["sha256"] == rechecked == current().item.sha256:
            raise AnalysisError("source_changed")
        return align(result, CUES, PROPOSED_SECONDS)

    def test_interrupted_attempt_then_explicit_retry_and_verified_original(self):
        with patch("core.analysis.gateway.GatewayClient.request") as external:
            with self.assertRaises(AnalysisError) as stopped:
                self.inspect("editor", interrupt=True)
            self.assertEqual(stopped.exception.code, "parser_resource_limit")
            first = self.inspect("editor")
            self.assertEqual(first, self.inspect("owner"))
        external.assert_not_called()
        self.assertEqual(DocumentEvidence.objects.count(), 1)
        self.assertEqual(self.item.sha256, sha256(self.raw).hexdigest())
        self.login("viewer")
        response = self.client.get(self.url("download", self.item, kind="document"))
        self.assertEqual(b"".join(response.streaming_content), self.raw)
        with self.assertRaises(PermissionDenied):
            self.inspect("viewer")

    def test_access_changes_and_archive_after_decode(self):
        with self.assertRaises(Http404):
            self.inspect("outsider")
        with self.assertRaises(Http404):
            self.inspect("outsider", scope=self.other_case)
        member = CaseMembership.objects.get(case=self.case, user=self.users["editor"])
        with self.assertRaises(Http404):
            self.inspect("editor", after=member.delete)
        with self.assertRaises(Http404):
            self.inspect("editor")

        def archive():
            set_evidence_archive(
                self.case.owner, self.case.pk, "document", self.item.pk, archived=True
            )

        with self.assertRaises(Http404):
            self.inspect("owner", after=archive)
        with self.assertRaises(Http404):
            self.inspect("owner")

    def test_revocation_while_rechecking_the_original(self):
        read = read_source
        reads = 0

        def revoke_on_second_read(*args, **kwargs):
            nonlocal reads
            verified = read(*args, **kwargs)
            reads += 1
            if reads == 2:
                CaseMembership.objects.get(
                    case=self.case, user=self.users["editor"]
                ).delete()
            return verified

        with (
            patch(f"{__name__}.read_source", side_effect=revoke_on_second_read),
            self.assertRaises(Http404),
        ):
            self.inspect("editor")
        self.assertEqual(reads, 2)

    def test_changed_bytes_after_decode(self):
        def replace():
            with self.item.file.storage.open(self.item.file.name, "wb") as stream:
                stream.write(self.raw[:-1] + b"!")

        with self.assertRaises(AnalysisError) as caught:
            self.inspect("editor", after=replace)
        self.assertEqual(caught.exception.code, "source_changed")
