"""Synthetic high-uptake locations on continuous maps; no patient writes."""
import unittest

import numpy as np
import SimpleITK as sitk

from app.modules.analysis.heatmap_targets import locate_targets, render_target_markers


def image(array, spacing=(1., 1., 1.), origin=(0., 0., 0.), direction=None):
    result = sitk.GetImageFromArray(array)
    result.SetSpacing(spacing); result.SetOrigin(origin)
    if direction is not None:
        result.SetDirection(direction)
    return result


class TargetLocationTests(unittest.TestCase):
    def scene(self, geometry=None):
        values = np.ones((18, 20, 24), dtype=np.float64)
        values[2:5, 3:6, 4:7] = 20
        values[3, 4, 5] = 40
        values[9:12, 12:15, 15:18] = 15
        values[10, 13, 16] = 30
        valid = np.ones_like(values, dtype=np.uint8)
        return image(values, **(geometry or {})), image(valid, **(geometry or {}))

    def test_peaks_use_physical_mri_geometry_and_forward_pet_transform(self):
        geometry = {'spacing': (1.5, 2., 3.), 'origin': (12., -16., 40.),
                    'direction': (0., -1., 0., 1., 0., 0., 0., 0., 1.)}
        heat, support = self.scene(geometry)
        matrix = np.asarray([[0., -2., 0., 5.], [2., 0., 0., -7.], [0., 0., 1., 11.], [0., 0., 0., 1.]])
        original = [sitk.GetArrayFromImage(value) for value in (heat, support)]
        targets = locate_targets(heat, support, matrix)
        self.assertEqual([target['id'] for target in targets], ['T01', 'T02'])
        self.assertEqual(targets[0]['mri_index'], [5, 4, 3])
        self.assertEqual(targets[0]['slice'], 3)
        np.testing.assert_allclose(targets[0]['target_lps_mm'], [4., -8.5, 49.])
        np.testing.assert_allclose(targets[0]['pet_lps_mm'], [22., 1., 60.])
        self.assertEqual(targets[0]['peak_value'], 40)
        self.assertEqual(targets[0]['volume_mm3'], 27 * 9)
        self.assertTrue(all('suspicion' not in target for target in targets))
        for value, before in zip((heat, support), original):
            np.testing.assert_array_equal(sitk.GetArrayFromImage(value), before)

    def test_outside_bright_values_nan_and_small_regions_do_not_become_targets(self):
        heat, support = self.scene()
        values, valid = sitk.GetArrayFromImage(heat), sitk.GetArrayFromImage(support)
        values[13:17, 1:5, 18:22] = 1e12
        valid[13:17, 1:5, 18:22] = 0
        values[0, 0, 0] = np.nan
        values[8, 8, 8] = 1e10  # A single 1 mm3 voxel does not meet the minimum.
        targets = locate_targets(image(values), image(valid), np.eye(4))
        self.assertEqual(len(targets), 2)
        self.assertEqual([target['peak_value'] for target in targets], [40, 30])
        for target in targets:
            x, y, z = target['mri_index']
            self.assertEqual(valid[z, y, x], 1)
            self.assertTrue(np.isfinite(values[z, y, x]))

    def test_uniform_zero_empty_or_nonfinite_signals_do_not_fabricate_positions(self):
        shape = (5, 6, 7)
        for constant in (0., 10., -3., np.nan):
            with self.subTest(value=constant):
                self.assertEqual(locate_targets(image(np.full(shape, constant)), image(np.ones(shape, dtype=np.uint8)), np.eye(4)), [])
        self.assertEqual(locate_targets(image(np.arange(210.).reshape(shape)), image(np.zeros(shape, dtype=np.uint8)), np.eye(4)), [])

    def test_equal_peaks_and_components_have_stable_mri_order_and_cap(self):
        values = np.ones((16, 32, 32), dtype=np.float64)
        for z in (2, 9):
            for y in (2, 10, 18):
                for x in (2, 10, 18):
                    values[z:z+3, y:y+3, x:x+3] = 20
        targets = locate_targets(image(values), image(np.ones_like(values, dtype=np.uint8)), np.eye(4))
        self.assertEqual(len(targets), 10)
        self.assertEqual(targets[0]['mri_index'], [2, 2, 2])
        positions = [tuple(reversed(target['mri_index'])) for target in targets]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual(targets, locate_targets(image(values), image(np.ones_like(values, dtype=np.uint8)), np.eye(4)))

    def test_mismatched_grid_or_invalid_transform_is_rejected(self):
        heat, support = self.scene()
        support.SetOrigin((1., 0., 0.))
        with self.assertRaises(ValueError): locate_targets(heat, support, np.eye(4))
        support.CopyInformation(heat)
        for matrix in (np.zeros((4, 4)), np.full((4, 4), np.nan), np.eye(3)):
            with self.assertRaises(ValueError): locate_targets(heat, support, matrix)


class TargetMarkerTests(unittest.TestCase):
    def test_markers_follow_native_xy_and_slice_without_changing_center_or_input(self):
        rgb = np.full((90, 130, 3), [20, 100, 180], dtype=np.uint8)
        before = rgb.copy()
        targets = [{'id': 'T01', 'slice': 4, 'mri_index': [95, 25, 4], 'included': True}]
        wrong = render_target_markers(rgb, targets, 5)
        np.testing.assert_array_equal(wrong, rgb)
        self.assertIsNot(wrong, rgb)
        actual = render_target_markers(rgb, targets, 4)
        self.assertTrue(np.any(actual[13:38, 80:124] != rgb[13:38, 80:124]))
        np.testing.assert_array_equal(actual[25, 95], rgb[25, 95])
        np.testing.assert_array_equal(actual[50:80, 5:35], rgb[50:80, 5:35])
        np.testing.assert_array_equal(rgb, before)
        selected = render_target_markers(rgb, targets, 4, 'T01')
        self.assertTrue(np.any(selected != actual))
        np.testing.assert_array_equal(selected[25, 95], rgb[25, 95])

    def test_excluded_invalid_and_outside_targets_leave_image_unchanged(self):
        rgb = np.full((40, 70, 3), 50, dtype=np.uint8)
        targets = [{'id': 'T01', 'slice': 2, 'mri_index': [20, 20, 2], 'included': False},
                   {'id': 'T02', 'slice': 2, 'mri_index': [900, 20, 2]},
                   {'id': 'T03', 'slice': 2, 'mri_index': [np.nan, 20, 2]}]
        np.testing.assert_array_equal(render_target_markers(rgb, targets, 2), rgb)
        with self.assertRaises(ValueError): render_target_markers(rgb.astype(float), targets, 2)

    def test_edge_and_neighbor_labels_keep_each_actual_peak_pixel(self):
        rgb = np.full((12, 15, 3), [13, 81, 167], dtype=np.uint8)
        targets = [{'id': f'T{i:02d}', 'slice': 0, 'mri_index': [x, y, 0]}
                   for i, (x, y) in enumerate([(0, 0), (6, 5), (14, 11), (8, 6)], 1)]
        actual = render_target_markers(rgb, targets, 0, 'T02')
        for target in targets:
            x, y, _ = target['mri_index']
            np.testing.assert_array_equal(actual[y, x], rgb[y, x])


if __name__ == '__main__':
    unittest.main()
