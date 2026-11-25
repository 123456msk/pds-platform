"""Continuous uptake overlays: physical mapping and mask-only color rendering.

All inputs are synthetic; these checks never load or modify patient records.
"""
import unittest

import numpy as np
import SimpleITK as sitk

from app.modules.analysis.hotspots import map_heatmap, palette_rgb, render_heatmap_slice


def image(array, origin=(0., 0., 0.), spacing=(1., 1., 1.), direction=None):
    value = sitk.GetImageFromArray(array)
    value.SetOrigin(origin)
    value.SetSpacing(spacing)
    if direction is not None:
        value.SetDirection(direction)
    return value


class HeatmapMappingTests(unittest.TestCase):
    def test_identity_preserves_uptake_inside_mri_mask_and_source_pixels(self):
        pixels = np.arange(5 * 6 * 7, dtype=np.float64).reshape(5, 6, 7) + .125
        pet_region = np.zeros_like(pixels, dtype=np.uint8)
        pet_region[1:4, 1:5, 1:6] = 1
        mri_region = np.zeros_like(pet_region)
        mri_region[2:4, 2:5, 2:5] = 1
        geometry = dict(origin=(-13., 17., 29.), spacing=(1.5, 2., 3.),
                        direction=(-1., 0., 0., 0., -1., 0., 0., 0., 1.))
        pet = image(pixels, **geometry)
        pet_mask = image(pet_region, **geometry)
        mri = image(np.zeros_like(pixels), **geometry)
        mri_mask = image(mri_region, **geometry)
        before = [sitk.GetArrayFromImage(value) for value in (pet, pet_mask, mri, mri_mask)]

        mapped, support, metadata = map_heatmap(pet, pet_mask, mri, mri_mask, np.eye(4))

        np.testing.assert_array_equal(sitk.GetArrayFromImage(mapped), np.where(mri_region, pixels, 0))
        np.testing.assert_array_equal(sitk.GetArrayFromImage(support), mri_region)
        self.assertEqual(mapped.GetPixelID(), sitk.sitkFloat64)
        self.assertEqual(support.GetPixelID(), sitk.sitkUInt8)
        for value in (mapped, support):
            self.assertEqual(value.GetSize(), mri.GetSize())
            self.assertEqual(value.GetOrigin(), mri.GetOrigin())
            self.assertEqual(value.GetSpacing(), mri.GetSpacing())
            self.assertEqual(value.GetDirection(), mri.GetDirection())
        self.assertEqual(metadata['mask_voxel_count'], int(mri_region.sum()))
        self.assertAlmostEqual(metadata['coverage_fraction'], 1)
        for value, original in zip((pet, pet_mask, mri, mri_mask), before):
            np.testing.assert_array_equal(sitk.GetArrayFromImage(value), original)

    def test_pull_transform_uses_mri_to_pet_physical_space_with_composed_affines(self):
        pixels = np.arange(4 * 5 * 6, dtype=np.float64).reshape(4, 5, 6) + 1
        mask = np.ones_like(pixels, dtype=np.uint8)
        # CT = MRI + (5, 0, 0); PET = 2 * CT. PET's grid origin/spacing make
        # corresponding physical positions land on equal native voxel indices.
        mri_to_ct = np.eye(4)
        mri_to_ct[0, 3] = 5
        ct_to_pet = np.diag([2., 2., 2., 1.])
        pet = image(pixels, origin=(10., 0., 0.), spacing=(2., 2., 2.))
        pet_mask = image(mask, origin=(10., 0., 0.), spacing=(2., 2., 2.))
        mri = image(np.zeros_like(pixels))
        mri_mask = image(mask)

        mapped, support, _ = map_heatmap(pet, pet_mask, mri, mri_mask, ct_to_pet @ mri_to_ct)

        np.testing.assert_array_equal(sitk.GetArrayFromImage(mapped), pixels)
        np.testing.assert_array_equal(sitk.GetArrayFromImage(support), mask)

    def test_translation_samples_pet_at_output_mri_plus_translation(self):
        pixels = np.broadcast_to(np.arange(9, dtype=np.float64), (4, 5, 9)).copy()
        all_pet = np.ones_like(pixels, dtype=np.uint8)
        mri_region = np.zeros_like(all_pet)
        mri_region[:, :, 1:6] = 1
        matrix = np.eye(4)
        matrix[0, 3] = 2

        mapped, support, _ = map_heatmap(image(pixels), image(all_pet), image(np.zeros_like(pixels)),
                                        image(mri_region), matrix)

        expected = np.zeros_like(pixels)
        expected[:, :, 1:6] = pixels[:, :, 3:8]
        np.testing.assert_array_equal(sitk.GetArrayFromImage(mapped), expected)
        np.testing.assert_array_equal(sitk.GetArrayFromImage(support), mri_region)

    def test_masked_linear_interpolation_excludes_bright_neighbors_and_nan(self):
        pixels = np.full((4, 5, 8), 1e9, dtype=np.float64)
        pixels[:, :, 2:5] = 20.
        pixels[2, 2, 2] = np.inf
        pixels[2, 2, 3] = np.nan
        pixels[2, 2, 4] = -np.inf
        region = np.zeros_like(pixels, dtype=np.uint8)
        region[:, :, 2:5] = 1
        matrix = np.eye(4)
        matrix[0, 3] = .25

        mapped, support, _ = map_heatmap(image(pixels), image(region), image(np.zeros_like(pixels)),
                                        image(region), matrix)
        values = sitk.GetArrayFromImage(mapped)
        valid = sitk.GetArrayFromImage(support) > 0

        self.assertTrue(np.isfinite(values).all())
        np.testing.assert_allclose(values[valid], 20., rtol=0, atol=1e-9)
        self.assertTrue(valid[1, 2, 4])  # .75 of this sample is inside the PET mask.
        self.assertEqual(values[1, 2, 4], 20.)  # Not dimmed to 15 or mixed with 1e9.
        self.assertFalse(valid[2, 2, 2:5].any())
        np.testing.assert_array_equal(values[region == 0], 0)

    def test_global_scale_is_finite_for_constant_or_zero_uptake(self):
        region = np.ones((3, 4, 5), dtype=np.uint8)
        for uptake in (0., 7.5):
            with self.subTest(uptake=uptake):
                pixels = np.full(region.shape, uptake, dtype=np.float64)
                mapped, support, metadata = map_heatmap(image(pixels), image(region), image(pixels),
                                                        image(region), np.eye(4))
                low, high = metadata['heatmap_range']
                self.assertTrue(np.isfinite([low, high]).all())
                self.assertLess(low, high)
                self.assertLessEqual(low, uptake)
                self.assertGreaterEqual(high, uptake)
                self.assertGreaterEqual(metadata['default_slice'], 0)
                self.assertLess(metadata['default_slice'], region.shape[0])
                np.testing.assert_array_equal(sitk.GetArrayFromImage(mapped), pixels)
                np.testing.assert_array_equal(sitk.GetArrayFromImage(support), region)
                if uptake == 0:
                    self.assertTrue(metadata['empty_signal'])

    def test_mismatched_masks_and_noninvertible_transform_are_rejected(self):
        pixels = image(np.ones((4, 5, 6), dtype=np.float64))
        region = image(np.ones((4, 5, 6), dtype=np.uint8))
        shifted = image(np.ones((4, 5, 6), dtype=np.uint8), origin=(1., 0., 0.))
        for pet_mask, mri_mask, matrix in [(shifted, region, np.eye(4)),
                                            (region, shifted, np.eye(4)),
                                            (region, region, np.zeros((4, 4)))]:
            with self.subTest(pet_mask=pet_mask.GetOrigin(), mri_mask=mri_mask.GetOrigin()):
                with self.assertRaises(ValueError):
                    map_heatmap(pixels, pet_mask, pixels, mri_mask, matrix)


class HeatmapRenderingTests(unittest.TestCase):
    def test_palette_is_continuous_blue_cyan_green_yellow_red(self):
        expected = np.array([[0, 0, 255], [0, 255, 255], [0, 255, 0],
                             [255, 255, 0], [255, 0, 0]])
        np.testing.assert_allclose(palette_rgb(np.linspace(0, 1, 5)), expected, atol=1)
        colors = np.asarray(palette_rgb(np.linspace(0, 1, 33)))
        self.assertEqual(len(np.unique(colors, axis=0)), 33)
        np.testing.assert_allclose(palette_rgb(np.array([-1., 2.])), expected[[0, 4]], atol=1)

    def test_colors_only_cover_mask_and_supported_pet_region(self):
        pixels = np.full((9, 11), 100., dtype=np.float64)
        region = np.zeros_like(pixels, dtype=np.uint8)
        region[2:7, 2:9] = 1
        support = region.copy()
        support[4, 5] = 0
        uptake = np.broadcast_to(np.linspace(0, 40, pixels.shape[1]), pixels.shape)
        base = np.full((*pixels.shape, 3), 127, dtype=np.uint8)

        output = render_heatmap_slice(pixels, region, uptake, support, [0, 200], [0, 40],
                                      opacity=.6, show_heatmap=True, show_outline=True)

        self.assertEqual(output.dtype, np.uint8)
        self.assertEqual(output.shape, base.shape)
        np.testing.assert_array_equal(output[region == 0], base[region == 0])
        np.testing.assert_array_equal(output[4, 5], base[4, 5])
        self.assertTrue(np.any(output[3, 3] != base[3, 3]))

    def test_heatmap_off_or_zero_opacity_reproduces_grayscale(self):
        pixels = np.arange(20, dtype=np.float64).reshape(4, 5)
        region = np.ones_like(pixels, dtype=np.uint8)
        expected = np.repeat((pixels / 20 * 255).astype(np.uint8)[:, :, None], 3, axis=2)
        for opacity, visible in [(0., True), (.7, False)]:
            with self.subTest(opacity=opacity, visible=visible):
                output = render_heatmap_slice(pixels, region, pixels, region, [0, 20], [0, 20],
                                              opacity=opacity, show_heatmap=visible, show_outline=False)
                np.testing.assert_array_equal(output, expected)

    def test_same_uptake_uses_same_color_across_different_mri_slices(self):
        # Opacity one isolates the color mapping from the MRI background.
        region = np.ones((4, 5), dtype=np.uint8)
        uptake = np.full(region.shape, 25., dtype=np.float64)
        first = render_heatmap_slice(np.full(region.shape, 10.), region, uptake, region,
                                     [0, 100], [0, 100], opacity=1., show_outline=False)
        second = render_heatmap_slice(np.full(region.shape, 90.), region, uptake, region,
                                      [0, 100], [0, 100], opacity=1., show_outline=False)
        np.testing.assert_array_equal(first, second)
        np.testing.assert_allclose(first[1, 2], [0, 255, 255], atol=1)


if __name__ == '__main__':
    unittest.main()
