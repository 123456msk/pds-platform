import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

import nibabel as nib
import numpy as np
import SimpleITK as sitk
from fastapi import HTTPException

from app.modules.analysis.algorithms.alignment.transforms import affine_transform, spatial_link, transform_matrix
from app.modules.analysis.contracts import PipelineContext, RangeSelection
from app.modules.analysis.pipeline import run_phase
from app.modules.imaging.spatial import describe_image
from app.modules.reading.remapping import _saved_transforms
from app.modules.reading.revisions import _refresh_mapped_coverage


class RemapRegression(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.manifest = 'results/transforms/manifest.json'
        self.mri_to_ct = np.eye(4)
        self.mri_to_ct[:3, 3] = [17, -9, 43]
        manifest = self.root / self.manifest
        manifest.parent.mkdir(parents=True)
        manifest.write_text(json.dumps({'reference_id': 'ct-frame', 'coordinate_system': 'LPS_mm',
                                        'mri_to_ct_lps': self.mri_to_ct.tolist()}))
        self.artifacts = {self.manifest: {'sha256': 'manifest-digest'}}
        self.sources = {kind: {'kind': kind} for kind in ('t2w', 'ct', 'dwi', 'adc')}
        self.result = {'pet_alignment_status': 'reference_unverified'}

    def plan(self):
        return _saved_transforms(self.result, self.sources, self.artifacts, lambda path: self.root / path)

    def test_mr_targets_use_distinct_transforms_with_and_without_original_tfm(self):
        dwi_to_mri = np.eye(4)
        dwi_to_mri[:3, 3] = [4, -2, 1]
        adc_to_mri = np.array([[0., -1, 0, 9], [1, 0, 0, 3], [0, 0, 1, -2], [0, 0, 0, 1]])
        for kind, matrix in [('dwi', dwi_to_mri), ('adc', adc_to_mri)]:
            self.sources[kind]['metadata'] = spatial_link('ct-frame', self.mri_to_ct @ matrix, 'rigid')
        relative = 'results/adc_target_to_t2w.tfm'
        sitk.WriteTransform(affine_transform(adc_to_mri), str(self.root / relative))
        self.artifacts[relative] = {}
        self.sources['adc']['metadata'].update(transform_file=relative, transform_direction='fixed_LPS_to_moving_LPS')
        transforms, skipped, _ = self.plan()
        self.assertEqual(list(transforms), ['ct', 'dwi', 'adc'])
        self.assertEqual([s['kind'] for s in skipped], ['pet'])
        np.testing.assert_allclose(transform_matrix(transforms['dwi']), dwi_to_mri)
        np.testing.assert_allclose(transform_matrix(transforms['adc']), adc_to_mri)
        np.testing.assert_allclose(transform_matrix(transforms['ct']), np.linalg.inv(self.mri_to_ct))
        self.sources['adc']['metadata'].update(spatial_link('ct-frame', self.mri_to_ct @ dwi_to_mri, 'rigid'))
        with self.assertRaises(HTTPException) as error:
            self.plan()
        self.assertEqual(error.exception.status_code, 409)

    def test_grids_alone_do_not_imply_an_mri_relationship(self):
        self.sources['dwi']['metadata'] = spatial_link('unrelated-frame', np.eye(4), 'rigid')
        transforms, skipped, _ = self.plan()
        self.assertEqual(list(transforms), ['ct'])
        self.assertEqual({s['kind'] for s in skipped if s['reason']}, {'pet', 'dwi', 'adc'})
        self.sources['adc']['metadata'] = {'transform_file': 'results/adc_target_to_t2w.tfm'}
        with self.assertRaises(HTTPException) as error:
            self.plan()
        self.assertEqual(error.exception.status_code, 409)

    def test_all_coverage_and_legacy_extra_ranges_reach_prediction(self):
        labels = np.zeros((7, 11, 13), np.uint8)
        labels[2:4, 5:8, 4:7] = 1
        result = {'ranges': {'provenance': {}}}
        for kind in ('t2w', 'ct', 'pet', 'dwi', 'adc'):
            pixels = np.stack([labels, labels], axis=-1) if kind == 'dwi' else labels
            image = nib.Nifti1Image(pixels, np.eye(4))
            image.header.set_xyzt_units('mm')
            source = {'kind': kind}
            _refresh_mapped_coverage(result, source, labels, describe_image(image))
            self.assertEqual(source['metadata']['analysis_range'], {'axis': 2, 'start': 4, 'end': 6})
            self.assertEqual(result['mapped_mask_ranges'][kind]['start'], 7)
        self.assertEqual(RangeSelection(**result['ranges']).mri, [4, 6])
        result['ranges'].update(dwi=[4, 6], adc=[4, 6])
        result['alignment'] = []
        ctx = PipelineContext(self.root / 'prediction', {}, {}, self.root, job_root=self.root)
        provider = Mock()
        provider.predict.return_value = {'score': 0}
        output = run_phase(ctx, {'prediction': provider}, 'prediction', result, stage_rel='prediction')
        self.assertEqual(output['prediction'], {'score': 0})
        provider.predict.assert_called_once_with(ctx, [])


if __name__ == '__main__':
    unittest.main()
