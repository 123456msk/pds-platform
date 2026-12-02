import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import nibabel as nib
import numpy as np
import SimpleITK as sitk

from app.modules.analysis.artifacts import sha256
from app.modules.analysis.hotspots import _compute, _current_result


class PsmaHeatmapTest(unittest.TestCase):
    def test_single_volume_pet_uses_saved_alignment_and_mask_revision(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            transform_path = root / 'alignment' / 'results' / 'transforms' / 'manifest.json'
            transform_path.parent.mkdir(parents=True)
            shape = (24, 24, 12)
            index = np.indices(shape)
            mri_mask = np.zeros(shape, dtype=np.uint8)
            mri_mask[4:16, 5:16, 3:9] = 1
            pet_mask = np.roll(mri_mask, 2, axis=0)
            pet = (1 + index[0] + index[1] + index[2]).astype(np.float32)
            # This voxel is outside the PET mask and must never determine a target.
            pet[22, 19, 6] = 10000
            volumes = {
                'mri.nii': np.zeros(shape, dtype=np.int16),
                'mri-mask.nii': mri_mask,
                'pet.nii': pet[..., None],
                'pet-mask.nii': pet_mask,
            }
            for name, data in volumes.items():
                image = nib.Nifti1Image(data, np.eye(4))
                image.header.set_xyzt_units('mm')
                nib.save(image, root / name)
            mr_to_ct, ct_to_pet = np.eye(4), np.eye(4)
            mr_to_ct[0, 3] = -3
            ct_to_pet[0, 3] = 1
            transform_path.write_text(json.dumps({'mri_to_ct_lps': mr_to_ct.tolist(),
                'ct_to_pet_lps': ct_to_pet.tolist()}), encoding='utf-8')
            items = [
                {'kind': 't2w', 'image': 'mri.nii', 'masks': {'wg': 'mri-mask.nii'}},
                {'kind': 'pet', 'image': 'pet.nii', 'masks': {'wg': 'pet-mask.nii'}},
            ]
            paths = [root / name for name in volumes] + [transform_path]
            artifacts = [{'path': path.relative_to(root).as_posix(), 'sha256': sha256(path)} for path in paths]
            result = {'alignment': items, 'artifacts': artifacts, 'pet_alignment_status': 'aligned',
                      'revision': {'id': 'old-mask'}}
            job = SimpleNamespace(id=1, input_snapshot={}, result=result)
            with patch('app.modules.analysis.hotspots._root', return_value=root):
                value = _compute(job, root / 'heatmap', {})
            self.assertEqual(value['coverage_fraction'], 1)
            self.assertEqual(value['targets_status'], 'ready')
            target, = value['targets']
            self.assertEqual(target['id'], 'T01')
            self.assertEqual(target['mri_index'], [15, 15, 8])
            self.assertEqual(target['target_lps_mm'], [-15, -15, 8])
            self.assertEqual(target['pet_lps_mm'], [-17, -15, 8])
            self.assertEqual(target['peak_value'], float(pet[17, 15, 8]))
            support = sitk.GetArrayFromImage(sitk.ReadImage(str(root / 'heatmap' / 'heatmap-support.nii')))
            np.testing.assert_array_equal(support.transpose(2, 1, 0), mri_mask)

            exam = SimpleNamespace(workflow={'hotspots': {
                **value, 'status': 'succeeded', 'source_job_id': 1, 'source_mask_revision': 'old-mask'}})
            self.assertIsNotNone(_current_result(exam, job))
            job.result = {**result, 'revision': {'id': 'edited-mask'}}
            self.assertIsNone(_current_result(exam, job))
            job.result = {**result, 'pet_alignment_status': 'reference_unverified'}
            self.assertIsNone(_current_result(exam, job))
