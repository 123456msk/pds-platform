"""Exercise full MRI and native PET planes with synthetic, non-clinical images."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import HTTPException
import numpy as np
import SimpleITK as sitk

from app.modules.analysis import hotspots as api
from app.modules.analysis import regional_pet_reader
from app.modules.analysis.artifacts import sha256


class RegionalPetReaderTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.directory = root / 'saved-map'
        self.directory.mkdir()
        inputs = root / 'inputs'
        inputs.mkdir()

        z, y, x = np.indices((5, 36, 44))
        self.mri = (10000 * z + 100 * y + x).astype(np.float64)
        self.mask = np.zeros_like(self.mri, dtype=np.uint8)
        self.mask[[1, 3], 15:19, 14:21] = 1
        self.saved_support = self.mask.copy()
        self.saved_support[3, 15, 14] = 0
        self.saved = np.where(self.mask, (self.mri % 10000) / 256, 0)
        pz, py, px = np.indices((7, 38, 50))
        self.pet = (1000 * pz + 10 * py + px + 0.25)
        self.pet[:, :, 40:44] = np.nan
        self.mri_path = inputs / 't2w.nii.gz'
        self.pet_path = inputs / 'pet.nii.gz'
        for path, pixels in [(self.directory / 't2w.nii', self.mri), (self.directory / 'mask.nii', self.mask),
                             (self.directory / 'heatmap.nii', self.saved),
                             (self.directory / 'heatmap-support.nii', self.saved_support),
                             (self.mri_path, self.mri), (self.pet_path, self.pet)]:
            self.write(path, pixels)

        affine = np.eye(4)
        affine[1, 3] = 2  # World +Y is voxel +X in this rotated grid.
        self.job = SimpleNamespace(id=8, volume_id='synthetic', result={'alignment': []}, input_snapshot={'series': {
            't2w': {'sha256': sha256(self.mri_path)}, 'pet': {'sha256': sha256(self.pet_path)}}})
        self.result = {'status': 'succeeded', 'revision': 'saved-r', 'display_mode': 'heatmap', 'source_job_id': 8,
                       'directory': 'saved-map', 'mri_to_pet_lps': affine.tolist(), 'default_slice': 3,
                       'window': [0, 45000]}
        exam = SimpleNamespace(workflow={'hotspots': self.result})
        for target, value in [(api, {'_exam': exam, 'source_job': self.job, '_root': root}),
                              (api.storage, {'absolute_path': self.directory})]:
            for name, result in value.items():
                patcher = patch.object(target, name, return_value=result)
                patcher.start()
                self.addCleanup(patcher.stop)

    @staticmethod
    def write(path, values, offset=(0., 0., 0.)):
        image = sitk.GetImageFromArray(values)
        image.SetOrigin((80., -20., 15.))
        image.SetSpacing((2., 3., 4.))
        image.SetDirection((0., -1., 0., 1., 0., 0., 0., 0., 1.))
        image.SetOrigin(image.TransformContinuousIndexToPhysicalPoint(tuple(map(float, offset))))
        sitk.WriteImage(image, str(path))

    def metadata(self):
        return json.loads(api.regional_metadata(1, 'saved-r', None, None).body)

    @staticmethod
    def decode(index, metadata):
        response = api.regional_plane(1, index, 'saved-r', None, None)
        height, width = metadata['height'], metadata['width']
        count = height * width
        assert response.headers['cache-control'] == 'private, no-store'
        assert len(response.body) == 18 * count
        return tuple(np.frombuffer(response.body, dtype=dtype, offset=offset * count, count=count).reshape(height, width)
                     for dtype, offset in [('<f8', 0), ('<f8', 8), ('u1', 16), ('u1', 17)])

    def test_full_mri_preserves_pixels_and_masked_uptake(self):
        metadata = self.metadata()
        self.assertEqual(metadata['slices'], list(range(5)))
        self.assertEqual(metadata['default_slice'], 3)
        self.assertEqual(metadata['crop_origin'], [0, 0])
        self.assertEqual(metadata['spacing'], [2., 3.])
        self.assertTrue(metadata['mri_full_fov'])
        self.assertTrue(metadata['mri_overlay_available'])
        self.assertEqual(metadata['mri_overlay_offset'], [0, 0, 0])
        self.assertTrue(metadata['pet_full_fov'])
        self.assertTrue(metadata['pet_context'])
        with patch.object(regional_pet_reader, '_prepare', side_effect=AssertionError('repeat requests should reuse metadata')):
            mri, pet, gland, support = self.decode(3, metadata)
        np.testing.assert_array_equal(mri, self.mri[3])
        np.testing.assert_array_equal(gland, self.mask[3])
        np.testing.assert_array_equal(support, self.saved_support[3])
        np.testing.assert_array_equal(pet, np.where(support, self.saved[3], 0))
        mri, pet, gland, support = self.decode(4, metadata)
        np.testing.assert_array_equal(mri, self.mri[4])
        self.assertFalse(np.any(pet))
        self.assertFalse(np.any(gland))
        self.assertFalse(np.any(support))
        np.testing.assert_allclose(metadata['pet_range'], np.percentile(self.saved[self.saved_support > 0], [5, 98]))
        self.assertGreater(metadata['pet_full_range'][1], metadata['pet_range'][1])

    def crop_saved_map(self, origin):
        self.result['default_slice'] = 2
        region = np.s_[1:4, 9:27, 7:30]
        for name, values in [('t2w.nii', self.mri), ('mask.nii', self.mask), ('heatmap.nii', self.saved),
                             ('heatmap-support.nii', self.saved_support)]:
            self.write(self.directory / name, values[region], origin)

    def test_recovers_saved_crop_in_verified_full_mri(self):
        self.crop_saved_map((7, 9, 1))
        metadata = self.metadata()
        self.assertEqual(metadata['slices'], list(range(5)))
        self.assertEqual(metadata['default_slice'], 3)
        self.assertEqual(metadata['mri_overlay_offset'], [7, 9, 1])
        self.assertTrue(metadata['mri_full_fov'])
        self.assertTrue(metadata['mri_overlay_available'])
        mri, pet, gland, support = self.decode(3, metadata)
        np.testing.assert_array_equal(mri, self.mri[3])
        np.testing.assert_array_equal(gland, self.mask[3])
        np.testing.assert_array_equal(support, self.saved_support[3])
        np.testing.assert_array_equal(pet, np.where(support, self.saved[3], 0))
        np.testing.assert_allclose(np.asarray(metadata['native_pet']['mri_to_pet_index']) @ [14, 15, 3, 1], [15, 15, 3, 1])

    def test_independent_native_masks_and_reusable_volume_assets(self):
        self.crop_saved_map((7, 9, 1))
        relative = 'inputs/pet-gland.nii.gz'
        path = self.pet_path.with_name('pet-gland.nii.gz')
        gland = np.zeros((3, 5, 6), dtype=np.uint8)
        gland[1:, 1:4, 2:5] = 1
        self.write(path, gland, (10, 6, 2))
        checksum = sha256(path)
        self.job.result.update(alignment=[{'kind': 'pet', 'masks': {'wg': relative}}],
                               artifacts=[{'path': relative, 'sha256': checksum}])
        self.result['source_hashes'] = {relative: checksum}
        meta = self.metadata()
        self.assertEqual(meta['mri_bounds'], [[14, 20], [15, 18], [1, 3]])
        self.assertEqual(meta['native_pet']['bounds'], [[12, 14], [7, 9], [3, 4]])
        self.assertEqual(meta['native_pet']['mask_offset'], [10, 6, 2])
        self.assertEqual(meta['local_volumes']['pet-mask'], checksum)
        asset = api.regional_file(1, 'pet-mask', 'saved-r', None, None)
        self.assertEqual(Path(asset.path), path)
        self.assertEqual(asset.headers['cache-control'], 'private, no-store')
        self.assertEqual(Path(api.regional_file(1, 'pet-mask', 'saved-r', None, None, version=checksum).path), path)
        with self.assertRaises(HTTPException) as stale_version:
            api.regional_file(1, 'pet-mask', 'saved-r', None, None, version='old-content')
        self.assertEqual(stale_version.exception.status_code, 409)
        count = self.pet.shape[1] * self.pet.shape[2]
        for index in [1, 3]:
            payload = api.regional_pet_plane(1, index, 'saved-r', None, None, contour=True).body
            pixels = np.frombuffer(payload, '<f8', count=count).reshape(self.pet.shape[1:])
            outline = np.frombuffer(payload, 'u1', offset=count*8).reshape(pixels.shape)
            np.testing.assert_array_equal(pixels, self.pet[index])
            expected = np.zeros_like(outline)
            if index == 3:
                expected[7:10, 12:15] = 1
            np.testing.assert_array_equal(outline, expected)
        self.result['source_hashes'] = {relative: 'a' * 64}
        self.assertNotIn('pet-mask', self.metadata()['local_volumes'])
        with self.assertRaises(HTTPException) as error:
            api.regional_file(1, 'pet-mask', 'saved-r', None, None)
        self.assertEqual(error.exception.status_code, 404)

    def test_unproved_crop_uses_verified_mri_without_overlay(self):
        self.crop_saved_map((7.25, 9, 1))
        metadata = self.metadata()
        self.assertTrue(metadata['mri_full_fov'])
        self.assertFalse(metadata['mri_overlay_available'])
        mri, pet, gland, support = self.decode(3, metadata)
        np.testing.assert_array_equal(mri, self.mri[3])
        self.assertFalse(np.any(pet))
        self.assertFalse(np.any(gland))
        self.assertFalse(np.any(support))

    def test_missing_original_mri_marks_saved_crop_as_partial(self):
        self.crop_saved_map((7, 9, 1))
        self.mri_path.unlink()
        metadata = self.metadata()
        self.assertFalse(metadata['mri_full_fov'])
        self.assertTrue(metadata['mri_overlay_available'])
        self.assertEqual(metadata['slices'], list(range(3)))
        mri, _, _, _ = self.decode(2, metadata)
        np.testing.assert_array_equal(mri, self.mri[3, 9:27, 7:30])

    def test_native_pet_keeps_fov_and_mri_to_pet_index_transform(self):
        metadata = self.metadata()
        native = metadata['native_pet']
        self.assertEqual((native['width'], native['height']), (50, 38))
        self.assertEqual(native['slices'], list(range(7)))
        self.assertEqual(native['default_slice'], 3)
        self.assertEqual(native['spacing'], [2., 3.])
        self.assertEqual(native['range'], [np.nanmin(self.pet), np.nanmax(self.pet)])
        point = np.asarray(native['mri_to_pet_index']) @ [14, 15, 3, 1]
        np.testing.assert_allclose(point, [15, 15, 3, 1])
        response = api.regional_pet_plane(1, 6, 'saved-r', None, None)
        self.assertEqual(response.headers['cache-control'], 'private, no-store')
        plane = np.frombuffer(response.body, dtype='<f8').reshape(38, 50)
        np.testing.assert_array_equal(plane, self.pet[6])
        self.assertEqual(metadata['mri_anatomical_axes']['axial'], {'axis': 2, 'reverse': True, 'count': 5})
        self.assertEqual(native['anatomical_axes']['axial'], {'axis': 2, 'reverse': True, 'count': 7})

    def test_deferred_metadata_and_first_planes_skip_the_pet_range_scan(self):
        with patch.object(regional_pet_reader, '_native_pet_range',
                          side_effect=AssertionError('the viewer must request the PET range explicitly')):
            metadata = json.loads(api.regional_metadata(1, 'saved-r', None, None, defer_range=True).body)
            self.assertNotIn('range', metadata['native_pet'])
            mri, _, _, _ = self.decode(3, metadata)
            np.testing.assert_array_equal(mri, self.mri[3])
            plane = api.regional_pet_plane(1, 3, 'saved-r', None, None)
            np.testing.assert_array_equal(np.frombuffer(plane.body, '<f8').reshape(38, 50), self.pet[3])
        response = api.regional_pet_range(1, 'saved-r', None, None)
        self.assertEqual(json.loads(response.body)['range'], [np.nanmin(self.pet), np.nanmax(self.pet)])
        with patch.object(regional_pet_reader, '_open_verified_volume',
                          side_effect=AssertionError('the exact range is cached by image version')):
            self.assertEqual(api.regional_pet_range(1, 'saved-r', None, None).body, response.body)

    def test_orientation_and_position_are_derived_from_both_original_grids(self):
        pet = sitk.ReadImage(str(self.pet_path))
        pet = sitk.Flip(pet, [True, False, False])
        sitk.WriteImage(pet, str(self.pet_path))
        self.job.input_snapshot['series']['pet']['sha256'] = sha256(self.pet_path)
        metadata = self.metadata()
        native = metadata['native_pet']
        mri_point = [14, 15, 3, 1]
        pet_point = np.asarray(native['mri_to_pet_index']) @ mri_point
        np.testing.assert_allclose(pet_point, [34, 15, 3, 1])
        np.testing.assert_allclose(np.asarray(native['affine_lps']) @ pet_point,
                                   np.asarray(self.result['mri_to_pet_lps']) @ np.asarray(metadata['mri_affine_lps']) @ mri_point)
        self.assertNotEqual(native['anatomical_axes']['coronal']['reverse'],
                            metadata['mri_anatomical_axes']['coronal']['reverse'])

    def test_missing_registration_keeps_native_pet_browsable(self):
        self.result.pop('mri_to_pet_lps')
        metadata = self.metadata()
        self.assertTrue(metadata['pet_full_fov'])
        native = metadata['native_pet']
        self.assertIsNone(native['mri_to_pet_index'])
        self.assertEqual(native['default_slice'], 3)
        response = api.regional_pet_plane(1, 6, 'saved-r', None, None)
        np.testing.assert_array_equal(np.frombuffer(response.body, dtype='<f8').reshape(38, 50), self.pet[6])

    def test_changed_source_falls_back_to_saved_gland(self):
        self.assertTrue(self.metadata()['pet_context'])
        self.write(self.pet_path, self.pet * 3)
        metadata = self.metadata()
        self.assertFalse(metadata['pet_context'])
        self.assertIsNone(metadata['native_pet'])
        _, pet, gland, support = self.decode(1, metadata)
        np.testing.assert_array_equal(support, gland)
        np.testing.assert_array_equal(pet, self.saved[1])
        with self.assertRaises(HTTPException) as unavailable:
            api.regional_pet_plane(1, 1, 'saved-r', None, None)
        self.assertEqual(unavailable.exception.status_code, 422)

    def test_wrong_revision_or_out_of_bounds_slice_is_rejected(self):
        with self.assertRaises(HTTPException) as outdated:
            api.regional_metadata(1, 'outdated-r', None, None)
        self.assertEqual(outdated.exception.status_code, 409)
        with self.assertRaises(HTTPException) as outside:
            api.regional_plane(1, 5, 'saved-r', None, None)
        self.assertEqual(outside.exception.status_code, 422)
        with self.assertRaises(HTTPException) as outside:
            api.regional_pet_plane(1, 7, 'saved-r', None, None)
        self.assertEqual(outside.exception.status_code, 422)
