import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import nibabel as nib
import numpy as np
from fastapi import HTTPException

from app.modules.analysis.artifacts import sha256
from app.modules.analysis.pipeline import ANALYSIS_MASK_VALIDATION_VERSION
from app.modules.reading import revisions


class RevisionValidationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.shape = (6, 9, 12)
        self.zones = ('wg', 'pz', 'tz')
        self.item = {'kind': 'ct', 'image': 'image.nii.gz',
                     'masks': {zone: f'{zone}.nii.gz' for zone in self.zones}}
        self.array = np.zeros(self.shape, dtype=np.uint8, order='F')
        self.array[2:4, 1:4, 4:9] = 1
        paths = {'image': self.item['image'], **self.item['masks']}
        for path in paths.values():
            self.write(path, np.eye(4), self.array)
        self.artifacts = {path: {'sha256': sha256(self.root / path)} for path in paths.values()}
        self.item['validation'] = {
            'analysis_mask_validation_version': ANALYSIS_MASK_VALIDATION_VERSION,
            'voxel_counts': {zone: 30 for zone in self.zones},
            'artifact_sha256': {role: self.artifacts[path]['sha256'] for role, path in paths.items()},
        }

    def write(self, path, affine, array):
        image = nib.Nifti1Image(array, affine)
        image.header.set_xyzt_units('mm')
        nib.save(image, self.root / path)

    def unchanged(self):
        return revisions._unchanged_validation(self.root, self.item, self.zones, self.artifacts)

    def test_reuse_verified_mask_statistics_without_decoding_other_modalities(self):
        with patch.object(revisions, '_binary_mask', side_effect=AssertionError('unexpected full decode')):
            self.assertEqual(self.unchanged()['voxel_counts'], self.item['validation']['voxel_counts'])

    def test_mask_byte_change_and_reference_grid_change_are_rejected(self):
        affine = np.diag([2., 2., 2., 1.])
        self.write(self.item['image'], affine, self.array)
        with self.assertRaises(HTTPException) as error:
            self.unchanged()
        self.assertEqual(error.exception.status_code, 422)
        self.write(self.item['image'], np.eye(4), self.array)
        self.write(self.item['masks']['wg'], np.eye(4), 1 - self.array)
        with self.assertRaises(HTTPException) as error:
            self.unchanged()
        self.assertEqual(error.exception.status_code, 409)

    def test_count_layers_matches_voxel_statistics_for_each_native_axis(self):
        for labels in (self.array, np.ascontiguousarray(self.array)):
            for axis in range(3):
                expected = np.count_nonzero(labels, axis=tuple(i for i in range(3) if i != axis))
                np.testing.assert_array_equal(revisions._count_layers(labels, axis), expected)
