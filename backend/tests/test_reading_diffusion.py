"""The reading catalogue maps DWI b-values to real volume indices."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import nibabel as nib
import numpy as np
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.modules.reading import api
from app.modules.reading.diffusion import diffusion_b_values


def volume(index, value):
    return {'index': index, 'b_value_s_per_mm2': value}


class ReadingDiffusionTests(unittest.TestCase):
    def test_reject_ambiguous_indices_and_preserve_unknown_values(self):
        self.assertEqual(diffusion_b_values({'volumes': [volume(1, 1300), volume(0, 0)]}, 2), [0, 1300])
        self.assertEqual(diffusion_b_values({'volumes': [volume(0, None), volume(1, 1300)]}, 2), [None, 1300])
        for invalid in ([volume(0, float('nan')), volume(1, -1)], [volume(1, 100), volume(1, 1300)],
                        [volume(2, 100), volume(1, 1300)], [volume(False, 100), volume(1, 1300)], [volume(0, 100)]):
            self.assertIsNone(diffusion_b_values({'volumes': invalid}, 2), invalid)

    def test_catalogue_labels_original_and_only_matching_result_content(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            nifti = root / 'dwi.nii'
            image = nib.Nifti1Image(np.zeros((4, 5, 6, 2), dtype=np.uint16), np.eye(4))
            image.header.set_xyzt_units('mm')
            nib.save(image, nifti)
            exam = SimpleNamespace(id=3, patient_id=4, exam_number='fixture', workflow={})
            row = SimpleNamespace(id=5, nifti_path='dwi.nii', volume_id='fixture', file_format='nifti',
                relative_path='', series_type='DWI', conversion_status='ready', review_status='confirmed', series_description='DWI')
            db = SimpleNamespace(get=lambda *_: SimpleNamespace(name=''), scalars=lambda *_: SimpleNamespace(all=lambda: [row]),
                scalar=lambda *_: 0)
            metadata = {'volumes': [volume(1, 1300), volume(0, 100)]}
            snapshot = {'series_id': 5, 'sha256': 'input-digest', 'model_input_metadata': metadata}
            job = SimpleNamespace(id=7, job_no='fixture', examination_id=3, volume_id='fixture', status='succeeded', output_path='fixture',
                input_snapshot={'series': {'dwi': snapshot}}, result={'phase': 'alignment',
                    'alignment': [{'kind': 'dwi', 'image': 'dwi.nii', 'series_id': 5}],
                    'artifacts': [{'id': 'img', 'path': 'dwi.nii', 'sha256': 'input-digest'}]})

            app = FastAPI()
            app.include_router(api.router, prefix='/api')
            app.dependency_overrides[api.clinical] = lambda: object()
            app.dependency_overrides[api.db_session] = lambda: db

            def read(client, params):
                response = client.get('/api/examinations/3/reading', params=params)
                self.assertEqual(response.status_code, 200)
                return response.json()['sources'][0]['image']

            with (TestClient(app) as client, patch.object(api, 'exam_record', return_value=exam),
                  patch.object(api, 'current_jobs', return_value=({'alignment': job}, [job])),
                  patch.object(api.storage, 'absolute_path', side_effect=lambda _, name: root if name == 'fixture' else root / name),
                  patch('app.modules.imaging.storage.model_input_metadata', return_value=metadata)):
                self.assertEqual(read(client, {'series_ids': 5})['diffusion_b_values'], [100, 1300])
                self.assertEqual(read(client, {'job_id': 7})['diffusion_b_values'], [100, 1300])
                job.result['artifacts'][0]['sha256'] = 'different-volume'
                self.assertNotIn('diffusion_b_values', read(client, {'job_id': 7}))
