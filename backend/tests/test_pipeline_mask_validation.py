"""Reuse complete mask checks only for the exact files the worker verified."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import nibabel as nib
import numpy as np
import SimpleITK as sitk

from app.modules.analysis import pipeline
from app.modules.analysis.algorithms.alignment import mr_rigid
from app.modules.analysis.algorithms.alignment import provider as alignment
from app.modules.analysis.algorithms.prediction.provider import feature_range_for_masks
from app.modules.analysis.artifacts import file_version
from app.modules.analysis.contracts import AnalysisError, MaskSet, PipelineContext, RangeSelection, VolumeInput, ZONES
from app.modules.analysis.geometry import spatial_image
from app.modules.analysis.image_inputs import ImageInput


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
        }, {}, self.root, job_root=self.root / 'job')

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
        }, 'segmentation', stage_rel='segmentation/attempt-1')
        for artifact in result['artifacts']:
            path = self.root / Path(artifact['path']).name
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
            validate_masks.assert_called_once_with(self.masks, require_model_topology=False)

    def test_changed_masks_cannot_reuse_prior_binary_validation(self):
        validation = self.validated_segmentation()
        invalid = np.zeros((4, 3, 2))
        invalid[0] = 2
        self.write_nifti('tz', invalid)
        with self.assertRaisesRegex(AnalysisError, '二值'):
            pipeline.validate_standard_output(self.context, self.masks, validation)

    def test_inherited_masks_accept_empty_whole_gland_and_overlapping_zones(self):
        validation = self.validated_segmentation()
        empty = np.zeros((4, 3, 2))
        overlapping = np.zeros_like(empty)
        overlapping[0, 0, 0] = 1
        self.write_nifti('wg', empty)
        self.write_nifti('pz', overlapping)
        self.write_nifti('tz', overlapping)
        for kind in ('t2w', 'ct', 'pet', 'dwi', 'adc'):
            with self.subTest(kind=kind):
                self.context.volumes[kind] = VolumeInput(1, kind, self.reference)
                masks = MaskSet(1, kind, self.reference, self.masks.masks)
                checked = pipeline.validate_standard_output(self.context, masks, validation)
                self.assertEqual(checked['voxel_counts'], {'wg': 0, 'pz': 1, 'tz': 1})
                self.assertFalse(checked['model_topology_validated'])

        with self.assertRaisesRegex(AnalysisError, '模型输出为空'):
            pipeline.validate_standard_output(self.context, self.masks, require_model_topology=True)

    def test_prediction_extent_includes_partitions_outside_whole_gland(self):
        masks = self.masks
        empty = np.zeros((4, 3, 2))
        pz = empty.copy()
        tz = empty.copy()
        pz[0, 0, 0], tz[3, 0, 0] = 1, 1
        self.write_nifti('wg', empty)
        self.write_nifti('pz', pz)
        self.write_nifti('tz', tz)
        selected = {'axis': 0, 'start': 1, 'end': 2}
        pet = MaskSet(1, 'pet', self.reference, masks.masks, {'analysis_range': selected})
        result = feature_range_for_masks(pet)
        self.assertEqual(result['requested_alignment_range'], selected)
        self.assertEqual(result['actual_feature_range'], {'axis': 0, 'start': 0, 'end': 3})
        self.assertTrue(result['expanded_for_confirmed_masks'])
        with self.assertRaisesRegex(AnalysisError, 'PET 的完整前列腺掩膜为空'):
            feature_range_for_masks(pet, required_zones=ZONES)

    def test_alignment_keeps_manual_region_voxels_outside_reviewed_slab(self):
        kinds = ('t2w', 'ct', 'pet', 'dwi', 'adc')
        descriptor = {'model_input_metadata': {'reference_id': 'test-frame'}}
        for index, kind in enumerate(kinds, 1):
            self.context.volumes[kind] = VolumeInput(index, kind, self.reference, metadata=descriptor)
        mri = spatial_image(self.reference)
        source = MaskSet(1, 't2w', self.reference, self.masks.masks, {'manual_revision': {'changed_voxels': 1}})
        ranges = RangeSelection((1, 1), (1, 1), (1, 1), {'native_axes': dict.fromkeys(kinds, 2)})
        with (
            patch.object(alignment, 'load_input', return_value=ImageInput(mri, 'mr_signal', 'nifti', {})),
            patch.object(alignment.legacy, '_detect_mri_centers', return_value=[]),
            patch.object(alignment.legacy, '_detect_ct_centers', return_value=[]),
            patch.object(alignment.legacy, '_similarity_transform', return_value=np.eye(3)[:2]),
            patch.object(mr_rigid, 'register', return_value=(sitk.Transform(3, sitk.sitkIdentity),
                         {'registration_accepted': True})),
        ):
            aligned = alignment.LandmarkAndMrAlignment().align(self.context, ranges, source)
        self.assertEqual(list((self.root / 'results').rglob('*.json')), [self.root / 'results/transforms/manifest.json'])
        self.assertEqual({item.kind for item in aligned}, set(kinds))
        for item in aligned:
            with self.subTest(kind=item.kind):
                self.assertEqual(item.metadata['mask_scope'], 'full_edited_mri_mask')
                for zone in ZONES:
                    np.testing.assert_array_equal(nib.load(item.masks[zone]).get_fdata(),
                                                  nib.load(source.masks[zone]).get_fdata())
