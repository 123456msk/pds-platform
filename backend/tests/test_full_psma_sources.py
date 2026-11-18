"""Exercise the PSMA viewer endpoints with an older analysis and uncropped inputs."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import HTTPException
import nibabel as nib
import numpy as np

from app.modules.analysis import hotspots
from app.modules.analysis.artifacts import sha256


class FullPsmaSourceTests(unittest.TestCase):
    def test_original_stacks_and_saved_crop_overlay(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            saved = root / 'heatmap'
            saved.mkdir()
            (root / 'inputs').mkdir()
            grid = np.diag([-1., -1., 1., 1.])
            cropped_grid = grid.copy()
            cropped_grid[:3, 3] = grid[:3, :3] @ [2, 3, 7]
            mri = np.arange(12 * 10 * 25, dtype=np.int16).reshape(12, 10, 25)
            pet = np.arange(9 * 7 * 495, dtype=np.int32).reshape(9, 7, 495)
            crop = mri[2:10, 3:9, 7:20]
            mask = np.zeros_like(crop, dtype=np.uint8)
            mask[3, 4, 11] = 1

            def write(relative, pixels, affine):
                path = root / relative
                image = nib.Nifti1Image(pixels, affine)
                image.header.set_xyzt_units('mm')
                nib.save(image, str(path))
                return sha256(path)

            mri_digest = write('inputs/t2w.nii.gz', mri, grid)
            pet_digest = write('imported-pet.nii.gz', pet, grid)
            write('cropped-pet.nii.gz', pet[:, :, 9:22], grid)
            write('heatmap/t2w.nii', crop, cropped_grid)
            write('heatmap/mask.nii', mask, cropped_grid)
            write('heatmap/heatmap.nii', mask * 9, cropped_grid)
            write('heatmap/heatmap-support.nii', mask, cropped_grid)
            job = SimpleNamespace(id=8, volume_id='test', output_path='.', input_snapshot={'series': {
                't2w': {'sha256': mri_digest},
                'pet': {'sha256': pet_digest, 'volume_id': 'test', 'nifti_path': 'imported-pet.nii.gz'},
            }}, result={'alignment': [{'kind': 'pet', 'image': 'cropped-pet.nii.gz'}]})
            region = {'status': 'succeeded', 'source_job_id': job.id, 'revision': 'older', 'display_mode': 'heatmap',
                      'directory': 'heatmap', 'default_slice': 11, 'mri_to_pet_lps': np.eye(4).tolist()}
            exam = SimpleNamespace(workflow={'hotspots': region})
            with (patch.object(hotspots, '_exam', return_value=exam),
                  patch.object(hotspots, 'source_job', return_value=job),
                  patch.object(hotspots.storage, 'absolute_path', side_effect=lambda volume, relative: (root / relative).resolve())):
                response = hotspots.regional_metadata(1, 'older', None, None)
                self.assertEqual(response.status_code, 200)
                info = json.loads(response.body)
                self.assertTrue(info['mri_full_fov'])
                self.assertTrue(info['pet_full_fov'])
                self.assertEqual(info['mri_overlay_offset'], [2, 3, 7])
                self.assertEqual(info['default_slice'], 18)
                self.assertEqual(info['slices'], list(range(25)))
                self.assertEqual(info['native_pet']['slices'], list(range(495)))
                self.assertEqual((info['width'], info['height']), (12, 10))
                count = 12 * 10
                for index in (0, 18, 24):
                    response = hotspots.regional_plane(1, index, 'older', None, None)
                    self.assertEqual(response.status_code, 200)
                    np.testing.assert_array_equal(np.frombuffer(response.body, '<f8', count=count).reshape(10, 12), mri[:, :, index].T)
                    gland = np.frombuffer(response.body, 'u1', count=count, offset=16 * count).reshape(10, 12)
                    self.assertEqual(int(gland.sum()), int(index == 18))
                    if index == 18:
                        self.assertEqual(gland[7, 5], 1)
                response = hotspots.regional_pet_plane(1, 494, 'older', None, None)
                self.assertEqual(response.status_code, 200)
                np.testing.assert_array_equal(np.frombuffer(response.body, '<f8').reshape(7, 9), pet[:, :, 494].T)

                write('imported-pet.nii.gz', pet + 1, grid)
                info = json.loads(hotspots.regional_metadata(1, 'older', None, None).body)
                self.assertIsNone(info['native_pet'])
                with self.assertRaises(HTTPException) as no_pet:
                    hotspots.regional_pet_plane(1, 0, 'older', None, None)
                self.assertEqual(no_pet.exception.status_code, 422)
