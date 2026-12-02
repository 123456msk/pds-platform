import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import nibabel as nib
import numpy as np
from fastapi import HTTPException, Request
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.models import AnalysisJob, AuditLog, Base, Examination, ImagingSeries, ImagingStudy, ImportJob, Patient
from app.modules.analysis.workflow import confirm_series


class SeriesReviewTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://')
        self.addCleanup(self.engine.dispose)
        Base.metadata.create_all(self.engine)
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        image = nib.Nifti1Image(np.zeros((2, 2, 2), dtype=np.int16), np.diag([-1., -1., -1., 1.]))
        image.header.set_xyzt_units('mm')
        nib.save(image, directory / 'series.nii')
        self.enterContext(patch('app.core.storage.absolute_path', side_effect=lambda volume, path: directory / path))
        self.request = Request({'type': 'http', 'method': 'POST', 'path': '/', 'headers': []})
        self.user = SimpleNamespace(id=1, display_name='Test')
        self.ids = {}
        with Session(self.engine) as db:
            patient = Patient(patient_number='PT-1', name='Test')
            exam = Examination(patient=patient, exam_number='EX-1', exam_date=date.today(), doctor='Test',
                               modalities=['MRI', 'CT', 'PET'])
            other = Examination(patient=patient, exam_number='EX-2', exam_date=date.today(), doctor='Test', modalities=['MRI'])
            db.add_all([exam, other])
            db.flush()
            for name, owner, modality, series_type in [
                ('t2w', exam, 'MRI', 'T2WI'), ('dwi', exam, 'MRI', 'DWI'), ('bad_dwi', exam, 'MRI', 'DWI'),
                ('ct', exam, 'CT', 'CT'), ('pet', exam, 'PET', 'PET'), ('other_t2w', other, 'MRI', 'T2WI'),
            ]:
                study = ImagingStudy(examination_id=owner.id, patient_id=patient.id, study_uid=name, modality=modality)
                series = ImagingSeries(study=study, series_uid=name, modality=modality, series_type=series_type,
                                       file_format='nifti', nifti_path='series.nii',
                                       parse_status='ready', conversion_status='ready', review_status='needs_review',
                                       error='已按文件名建议分类，请核对')
                if name == 'bad_dwi':
                    series.conversion_status = 'failed'
                    series.conversion_error = '转换失败'
                db.add(series)
                db.flush()
                self.ids[name] = series.id
            self.exam_id, self.patient_id = exam.id, patient.id
            db.commit()

    def confirm(self, **scope):
        with Session(self.engine) as db:
            return confirm_series(self.exam_id, self.request, user=self.user, db=db, **scope)

    def test_confirm_one_subtype_then_all(self):
        first = self.confirm(modality='MRI', series_type='T2WI')
        self.assertEqual(first, {'confirmed': 1, 'already_confirmed': 0, 'skipped': 0, 'items': [
            {'series_id': self.ids['t2w'], 'status': 'confirmed', 'reason': ''},
        ]})
        again = self.confirm(modality='MRI', series_type='T2WI')
        self.assertEqual((again['confirmed'], again['already_confirmed']), (0, 1))
        with Session(self.engine) as db:
            self.assertEqual(db.get(Examination, self.exam_id).workflow['revision'], 1)
            self.assertEqual(db.get(ImagingSeries, self.ids['t2w']).error, '')
            for key in ('dwi', 'bad_dwi', 'ct', 'pet', 'other_t2w'):
                self.assertEqual(db.get(ImagingSeries, self.ids[key]).review_status, 'needs_review')
        overall = self.confirm()
        self.assertEqual((overall['confirmed'], overall['already_confirmed'], overall['skipped']), (3, 1, 1))
        self.assertNotIn(self.ids['other_t2w'], [item['series_id'] for item in overall['items']])
        with Session(self.engine) as db:
            self.assertEqual(db.get(Examination, self.exam_id).workflow['revision'], 2)
            self.assertEqual(db.scalars(select(AuditLog.action).order_by(AuditLog.id)).all(),
                             ['核查 MRI / T2WI', '核查 MRI / T2WI', '一键核查'])

    def test_modality_scope_reports_blocked_series(self):
        result = self.confirm(modality='MRI')
        self.assertEqual((result['confirmed'], result['already_confirmed'], result['skipped']), (2, 0, 1))
        blocked = next(item for item in result['items'] if item['status'] == 'blocked')
        self.assertEqual(blocked, {'series_id': self.ids['bad_dwi'], 'status': 'blocked', 'reason': '转换失败'})
        with self.assertRaises(HTTPException) as empty:
            self.confirm(modality='MRI', series_type='PET')
        self.assertEqual(empty.exception.status_code, 409)

    def test_import_analysis_and_archive_prevent_approval(self):
        with Session(self.engine) as db:
            job = ImportJob(job_no='IMPORT-1', examination_id=self.exam_id, patient_id=self.patient_id, status='converting')
            db.add(job)
            db.commit()
            with self.assertRaisesRegex(HTTPException, '正在导入'):
                self.confirm(modality='CT', series_type='CT')
            job.status = 'ready'
            analysis = AnalysisJob(job_no='JOB-1', examination_id=self.exam_id, patient_id=self.patient_id,
                                   modality='MRI', status='running')
            db.add(analysis)
            db.commit()
            with self.assertRaisesRegex(HTTPException, 'AI 分析正在'):
                self.confirm(modality='CT', series_type='CT')
            analysis.status = 'succeeded'
            db.get(Examination, self.exam_id).workflow = {'archived_report_id': 1}
            db.commit()
            with self.assertRaisesRegex(HTTPException, '已归档'):
                self.confirm()
            self.assertEqual(db.get(ImagingSeries, self.ids['ct']).review_status, 'needs_review')
