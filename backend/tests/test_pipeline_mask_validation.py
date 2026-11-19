"""Reuse complete mask checks only for the exact files the worker verified."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import nibabel as nib
import numpy as np

from app.modules.analysis import pipeline
from app.modules.analysis.artifacts import file_version
from app.modules.analysis.contracts import AnalysisError, MaskSet, PipelineContext, RangeSelection, VolumeInput


class PipelineMaskValidationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.reference = self.write_nifti('image', np.ones((4, 3, 2)))
        pz = np.zeros((4, 3, 2))
        pz[0] = 1
        tz = np.zeros_like(pz)
        tz[1] = 1
        self.masks = MaskSet(1, 't2w', self.reference, {
            'wg': self.write_nifti('wg', pz + tz),
            'pz': self.write_nifti('pz', pz),
            'tz': self.write_nifti('tz', tz),
        })
        self.context = PipelineContext(self.root, {
            't2w': VolumeInput(1, 't2w', self.reference),
        }, {}, self.root)

    def write_nifti(self, name, values):
        path = self.root / f'{name}.nii.gz'
        image = nib.Nifti1Image(values.astype(np.uint8), np.diag([-1., -1., -1., 1.]))
        image.header.set_xyzt_units('mm')
        nib.save(image, path)
        return path

    def validated_segmentation(self):
        result = pipeline.run_phase(self.context, {
            'localization': SimpleNamespace(locate=lambda _: RangeSelection((0, 1), (0, 1), (0, 1), {})),
            'segmentation': SimpleNamespace(segment=lambda *_: self.masks),
        }, 'segmentation')
        for artifact in result['artifacts']:
            path = self.root / artifact['path']
            self.context.verified_artifacts[path] = (file_version(path), artifact['sha256'])
        return result['segmentation']['validation']

    def test_verified_artifacts_reuse_prior_mask_checks(self):
        validation = self.validated_segmentation()
        self.assertEqual(validation['voxel_counts'], {'wg': 12, 'pz': 6, 'tz': 6})
        with patch.object(pipeline, 'validate_masks') as validate_masks:
            self.assertEqual(pipeline.validate_standard_output(self.context, self.masks, validation), validation)
            validate_masks.assert_not_called()

    def test_legacy_validation_requires_a_full_check(self):
        validation = self.validated_segmentation()
        validation.pop('artifact_sha256')
        with patch.object(pipeline, 'validate_masks', wraps=pipeline.validate_masks) as validate_masks:
            pipeline.validate_standard_output(self.context, self.masks, validation)
            validate_masks.assert_called_once_with(self.masks)

    def test_changed_masks_cannot_reuse_prior_topology(self):
        validation = self.validated_segmentation()
        overlapping = np.zeros((4, 3, 2))
        overlapping[0] = 1
        self.write_nifti('tz', overlapping)
        with self.assertRaisesRegex(AnalysisError, '重叠'):
            pipeline.validate_standard_output(self.context, self.masks, validation)
