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
from app.modules.analysis.confirmation import validate_for_confirmation
from app.modules.analysis.workflow import StageConfirmation, confirm_stage
from app.modules.imaging.spatial import describe_path
from app.modules.reading.api import MaskPatchInput, MaskRevisionInput, save_mask_files, save_mask_patch, save_mask_revision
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
    def nonzero(path):
        data = np.asanyarray(nib.load(path).dataobj)
        return np.flatnonzero(data.ravel(order='F')).tolist()

    def current_masks(self):
        job = self.db.get(AnalysisJob, self.job_id)
        return {zone: self.original_root / path for zone, path in job.result['segmentation']['masks'].items()}

    def submit(self, masks, payload=None):
        request_body = MaskPatchInput(**(payload or self.payload), masks=masks)
        return save_mask_patch(self.exam_id, request_body, None, SimpleNamespace(id=1), self.db)

    def test_save_patch_versions_only_changed_masks_in_the_same_job(self):
        first = self.submit({'pz': [{'index': 1, 'label': 1}]}, {**self.payload, 'base_mask_revision': ''})
        self.assertEqual(first['job_id'], self.job_id)
        paths = self.current_masks()
        self.assertEqual(self.nonzero(self.original_root / 'pz.nii.gz'), [2, 3])
        self.assertEqual(self.nonzero(paths['pz']), [1, 2, 3])
        self.assertEqual(paths['tz'], self.original_root / 'tz.nii.gz')
        self.assertEqual(paths['wg'], self.original_root / 'wg.nii.gz')
        self.assertEqual(first['validation_issues'], [])

        with self.assertRaises(HTTPException) as error:
            self.submit({'tz': [{'index': 1, 'label': 1}]}, {**self.payload, 'base_mask_revision': ''})
        self.assertEqual(error.exception.status_code, 409)
        second = self.submit({'tz': [{'index': 1, 'label': 1}]},
                             {**self.payload, 'base_mask_revision': first['mask_revision']})
        self.assertEqual(second['job_id'], self.job_id)
        latest = self.current_masks()
        self.assertEqual(latest['pz'], paths['pz'])
        self.assertEqual(self.nonzero(latest['tz']), [1, 3, 4])
        self.assertEqual(self.nonzero(paths['tz']), [3, 4])

    def test_confirm_rejects_an_outdated_mask_revision(self):
        saved = self.submit({'pz': [{'index': 1, 'label': 1}]})
        user = SimpleNamespace(id=1)
        with self.assertRaises(HTTPException) as error:
            confirm_stage(self.job_id, None, user, self.db, StageConfirmation(mask_revision=''))
        self.assertEqual(error.exception.status_code, 409)
        with patch('app.modules.analysis.workflow.choices', return_value=([], {}, [])), \
                patch('app.modules.analysis.workflow.audit'):
            result = confirm_stage(self.job_id, None, user, self.db,
                                   StageConfirmation(mask_revision=saved['mask_revision']))
        self.assertEqual(result['result']['review_status'], 'confirmed')

    def test_failed_second_mask_write_leaves_previous_revision_visible(self):
        previous = self.current_masks()
        writer = revisions._write_mask
        def write(path, image, values):
            if path.name.endswith('tz_mask.nii.gz'):
                raise OSError('simulated disk write failure')
            writer(path, image, values)
        with patch.object(revisions, '_write_mask', side_effect=write), self.assertRaises(OSError):
            self.submit({'pz': [{'index': 1, 'label': 1}], 'tz': [{'index': 1, 'label': 1}]})
        self.assertEqual(self.current_masks(), previous)
        self.assertEqual(self.nonzero(previous['pz']), [2, 3])
        self.assertEqual(list(self.original_root.rglob('.pending-*')), [])

    def test_rejects_invalid_patch_without_publishing_any_revision(self):
        for masks in ({'wg': [{'index': 8, 'label': 1}], 'pz': [{'index': 200, 'label': 1}]},
                      {'pz': [{'index': 1, 'label': 1}, {'index': 1, 'label': 0}]}):
            with self.assertRaises(HTTPException) as error:
                self.submit(masks)
            self.assertEqual(error.exception.status_code, 422)
        with self.assertRaises(ValidationError):
            self.submit({'wg': [{'index': 1, 'label': 2}]})
        self.assertEqual([job.id for job in self.db.scalars(select(AnalysisJob))], [self.job_id])
        self.assertEqual(list(self.volume.rglob('revision-1')), [])
        self.assertEqual(list(self.volume.rglob('.pending-*')), [])
        self.assertEqual(self.nonzero(self.original_root / 'wg.nii.gz'), [1, 2, 3, 4])

    def test_conflicts_if_source_artifact_changed(self):
        self.write_nifti(self.original_root / 'tz.nii.gz', [1, 3, 4])
        with self.assertRaises(HTTPException) as error:
            self.submit({'pz': [{'index': 1, 'label': 1}]})
        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(list(self.volume.rglob('revision-1')), [])

    def test_empty_whole_gland_and_overlapping_uncontained_zones_can_be_confirmed(self):
        saved = self.submit({
            'wg': [{'index': index, 'label': 0} for index in (1, 2, 3, 4)],
            'pz': [{'index': 8, 'label': 1}],
            'tz': [{'index': 8, 'label': 1}],
        })
        self.assertEqual(saved['validation_issues'], [])
        latest = self.db.get(AnalysisJob, saved['job_id'])
        self.assertEqual(self.nonzero(self.current_masks()['wg']), [])
        self.assertEqual(self.nonzero(self.current_masks()['pz']), [2, 3, 8])
        self.assertEqual(self.nonzero(self.current_masks()['tz']), [3, 4, 8])
        validation = latest.result['segmentation']['validation']
        self.assertEqual(validation['voxel_counts'], {'wg': 0, 'pz': 3, 'tz': 3})
        with patch.object(revisions, 'validate_revision_for_confirmation') as fallback:
            validate_for_confirmation(latest)
        fallback.assert_not_called()

        # Older drafts with the same geometry must pass when revalidated in any modality.
        for kind in ('t2w', 'ct', 'pet', 'dwi', 'adc'):
            with self.subTest(kind=kind):
                source = {**latest.result['segmentation'], 'kind': kind,
                          'validation': {**validation, 'topology_valid': False}}
                job = SimpleNamespace(volume_id=latest.volume_id, output_path=latest.output_path,
                                      result={**latest.result, 'phase': 'alignment', 'alignment': [source]})
                validate_for_confirmation(job)

    def test_legacy_labels_leave_untouched_outside_and_overlapping_regions_intact(self):
        first = self.submit({'pz': [{'index': 8, 'label': 1}]})
        payload = {**self.payload, 'job_id': first['job_id'], 'base_source_id': first['source_id']}
        saved = save_mask_revision(self.exam_id,
            MaskRevisionInput(**payload, changes=[{'index': 1, 'label': 0}]),
            None, SimpleNamespace(id=1), self.db)
        self.assertEqual(saved['job_id'], self.job_id)
        self.assertEqual(self.nonzero(self.current_masks()['wg']), [2, 3, 4])
        self.assertEqual(self.nonzero(self.current_masks()['pz']), [2, 3, 8])
        self.assertEqual(self.nonzero(self.current_masks()['tz']), [3, 4])

    def test_multipart_fallback_accepts_lossless_gzip_masks(self):
        replacement = self.volume / 'replacement.nii.gz'
        self.write_nifti(replacement, [1, 2, 3, 8])
        masks = [UploadFile(BytesIO(path.read_bytes()), filename=f'{zone}.nii.gz')
                 for zone, path in [('wg', self.original_root / 'wg.nii.gz'), ('pz', replacement),
                                    ('tz', self.original_root / 'tz.nii.gz')]]
        saved = save_mask_files(self.exam_id, None, mask_files=masks, user=SimpleNamespace(id=1),
                                db=self.db, **self.payload)
        latest = self.db.get(AnalysisJob, saved['job_id'])
        self.assertEqual(self.nonzero(self.current_masks()['pz']), [1, 2, 3, 8])
        self.assertEqual(saved['validation_issues'], [])
        validate_for_confirmation(latest)
