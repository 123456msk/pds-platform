"""Check mask revision storage and lineage with synthetic masks."""
from datetime import date
from io import BytesIO
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import HTTPException, UploadFile
import nibabel as nib
import numpy as np
from pydantic import ValidationError
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.models import AnalysisJob, Base, Examination, Patient
from app.modules.analysis.artifacts import artifact_index, sha256
from app.modules.imaging.spatial import describe_path
from app.modules.reading.api import MaskPatchInput, save_mask_files, save_mask_patch
from app.modules.reading import revisions


class MaskRevisionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.volume = Path(directory.name)
        patches = (patch('app.core.storage.resolve_volume', return_value=self.volume),
                   patch.object(revisions, 'audit'))
        for mock in patches:
            mock.start()
            self.addCleanup(mock.stop)
        engine = create_engine('sqlite://')
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        self.db = Session(engine)
        self.addCleanup(self.db.close)
        patient = Patient(patient_number='MASK-TEST', name='Synthetic', sex='male', age=60)
        self.db.add(patient)
        self.db.flush()
        exam = Examination(patient_id=patient.id, exam_number='MASK-TEST-EXAM',
                           exam_date=date(2026, 1, 1), doctor='Synthetic', modalities=['MRI'], workflow={'revision': 1})
        self.db.add(exam)
        self.db.flush()
        self.original_root = self.volume / 'original'
        self.original_root.mkdir()
        image_path = self.original_root / 't2w.nii.gz'
        self.write_nifti(image_path, [])
        masks = {'wg': 'wg.nii.gz', 'pz': 'pz.nii.gz', 'tz': 'tz.nii.gz'}
        for zone, indices in {'wg': [1, 2, 3, 4], 'pz': [2, 3], 'tz': [3, 4]}.items():
            self.write_nifti(self.original_root / masks[zone], indices)
        source = {'kind': 't2w', 'image': image_path.name, 'masks': masks}
        result = {'phase': 'segmentation', 'segmentation': source,
                  'artifacts': artifact_index(self.original_root), 'review_status': 'confirmed'}
        job = AnalysisJob(job_no='MASK-BASE', patient_id=patient.id, examination_id=exam.id, modality='MRI',
                          status='succeeded', input_snapshot={'phase': 'segmentation', 'workflow_revision': 1},
                          result=result, volume_id='v01', output_path='original')
        self.db.add(job)
        self.db.commit()
        self.job_id = job.id
        self.exam_id = exam.id
        self.payload = {'job_id': job.id, 'kind': 't2w', 'base_source_id': f'job-{job.id}-t2w',
                        'base_grid_id': describe_path(image_path)['grid_id'], 'base_image_content_id': sha256(image_path)}

    @staticmethod
    def write_nifti(path, indices):
        data = np.zeros((3, 4, 5), dtype=np.uint8, order='F')
        data.ravel(order='F')[indices] = 1
        nib.save(nib.Nifti1Image(data, np.eye(4)), path)

    @staticmethod
    def nonzero(root, zone):
        data = np.asanyarray(nib.load(root / f'{zone}.nii.gz').dataobj)
        return np.flatnonzero(data.ravel(order='F')).tolist()

    def submit(self, masks, payload=None):
        request_body = MaskPatchInput(**(payload or self.payload), masks=masks)
        return save_mask_patch(self.exam_id, request_body, None, SimpleNamespace(id=1), self.db)

    def test_save_patch_preserves_other_zones_and_advances_lineage(self):
        first = self.submit({'pz': [{'index': 1, 'label': 1}]})
        old = self.db.get(AnalysisJob, self.job_id)
        edited = self.db.get(AnalysisJob, first['job_id'])
        edited_root = self.volume / edited.output_path
        self.assertEqual(edited.result['edited_from_job_id'], old.id)
        self.assertEqual(edited.result['edits'][-1]['changed_voxels'], 1)
        self.assertEqual(self.nonzero(self.original_root, 'pz'), [2, 3])
        self.assertEqual(self.nonzero(edited_root, 'pz'), [1, 2, 3])
        self.assertEqual(self.nonzero(edited_root, 'tz'), [3, 4])
        self.assertEqual(sha256(edited_root / 'tz.nii.gz'), sha256(self.original_root / 'tz.nii.gz'))
        self.assertEqual(first['validation_issues'], [])

        second_payload = {**self.payload, 'job_id': edited.id, 'base_source_id': first['source_id']}
        second = self.submit({'tz': [{'index': 1, 'label': 1}]}, second_payload)
        latest = self.db.get(AnalysisJob, second['job_id'])
        self.assertEqual(latest.result['edited_from_job_id'], edited.id)
        self.assertEqual(self.nonzero(self.volume / latest.output_path, 'pz'), [1, 2, 3])
        self.assertEqual(self.nonzero(self.volume / latest.output_path, 'tz'), [1, 3, 4])
        with self.assertRaises(HTTPException) as error:
            self.submit({'wg': [{'index': 1, 'label': 0}]})
        self.assertEqual(error.exception.status_code, 409)

    def test_rejects_invalid_patch_without_publishing_any_revision(self):
        for masks in ({'pz': [{'index': 200, 'label': 1}]},
                      {'pz': [{'index': 1, 'label': 1}, {'index': 1, 'label': 0}]}):
            with self.assertRaises(HTTPException) as error:
                self.submit(masks)
            self.assertEqual(error.exception.status_code, 422)
        with self.assertRaises(ValidationError):
            self.submit({'wg': [{'index': 1, 'label': 2}]})
        self.assertEqual([job.id for job in self.db.scalars(select(AnalysisJob))], [self.job_id])
        self.assertEqual(list(self.volume.rglob('revision-1')), [])
        self.assertEqual(list(self.volume.rglob('.pending')), [])

    def test_conflicts_if_source_artifact_changed(self):
        self.write_nifti(self.original_root / 'tz.nii.gz', [1, 3, 4])
        with self.assertRaises(HTTPException) as error:
            self.submit({'pz': [{'index': 1, 'label': 1}]})
        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(list(self.volume.rglob('revision-1')), [])

    def test_multipart_fallback_accepts_lossless_gzip_masks(self):
        replacement = self.volume / 'replacement.nii.gz'
        self.write_nifti(replacement, [1, 2, 3])
        masks = [UploadFile(BytesIO(path.read_bytes()), filename=f'{zone}.nii.gz')
                 for zone, path in [('wg', self.original_root / 'wg.nii.gz'), ('pz', replacement),
                                    ('tz', self.original_root / 'tz.nii.gz')]]
        saved = save_mask_files(self.exam_id, None, mask_files=masks, user=SimpleNamespace(id=1),
                                db=self.db, **self.payload)
        latest = self.db.get(AnalysisJob, saved['job_id'])
        self.assertEqual(self.nonzero(self.volume / latest.output_path, 'pz'), [1, 2, 3])
