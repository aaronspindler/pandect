"""Qualify a manual comparison on generated scans, never on case originals."""

from unittest import TestCase

import numpy as np

from image.tests.form_scans import (
    FIELDS,
    changed_fields,
    compare_scans,
    form,
    moved,
    render_trial,
)


class FormScanTests(TestCase):
    def test_marks_hold_out_a_check_and_do_not_follow_edited_fields(self):
        first = form()
        original = first.copy()
        for movement in ("rotation", "skew", "margin crop"):
            with self.subTest(movement=movement):
                control = moved(first, movement)
                changed = moved(form(changed=True), movement)
                kept = changed.copy()
                aligned = compare_scans(first, changed)
                same = compare_scans(first, control)
                self.assertLessEqual(aligned["error"], 2)
                # At native size, a fixed window also sees the shifted printed ink.
                self.assertEqual(changed_fields(first, control), set(FIELDS))
                self.assertEqual(changed_fields(first, changed), set(FIELDS))
                np.testing.assert_array_equal(aligned["matrix"], same["matrix"])
                self.assertEqual(
                    changed_fields(first, aligned["aligned"]), {"Total", "Approval"}
                )
                self.assertFalse(changed_fields(first, same["aligned"]))
                np.testing.assert_array_equal(changed, kept)
                np.testing.assert_array_equal(original, first)

    def test_independent_error_in_scan_b_pixels_and_invalid_layout_block_alignment(
        self,
    ):
        a = form()
        displaced = compare_scans(a, form(offset=(9, 12)))
        self.assertAlmostEqual(displaced["error"], 15)
        self.assertNotIn("aligned", displaced)
        self.assertIn("aligned", compare_scans(a, form(offset=(0, 2))))
        self.assertNotIn("aligned", compare_scans(a, form(offset=(0, 3))))
        self.assertNotIn("aligned", compare_scans(a, form(revision="B"), revision="B"))
        self.assertNotIn("aligned", compare_scans(a, a[:-150]))
        self.assertNotIn("aligned", compare_scans(a, np.full_like(a, 255)))

    def test_print_jitter_can_still_look_like_a_change(self):
        a = form()
        jitter = a.copy()
        jitter[426:497] = np.roll(a[426:497], 4, axis=1)
        trial = compare_scans(a, jitter)
        self.assertAlmostEqual(trial["error"], 0)
        self.assertEqual(changed_fields(a, trial["aligned"]), {"Date"})

    def test_review_sheet_cites_every_region_and_both_originals_offline(self):
        html = render_trial()
        for field in FIELDS:
            self.assertIn(field, html)
        self.assertEqual(html.count('class="marked-image-preview"'), 6)
        for key in ("a", "b"):
            self.assertIn(f'href="#original-{key}"', html)
        self.assertNotIn("<script", html)
        self.assertNotIn("https://", html)
        self.assertNotIn("animation", html)
