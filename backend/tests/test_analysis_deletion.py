"""Analysis deletion resets dependent reports without touching unrelated runs."""
from datetime import date
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.models import Base, Patient, Examination, AnalysisJob, Report
from app.modules.analysis.deletion import deletion_plan_many, delete_analyses
from app.modules.analysis.workflow import current_jobs
from app.modules.patients.dashboard import summarize
from app.modules.reports.editor import current_report, view, change_report, Edit, Document


class AnalysisDeletionTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://')
        Base.metadata.create_all(self.engine)
        self.db = Session(self.engine)
        self.addCleanup(self.engine.dispose)
        self.addCleanup(self.db.close)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for name, value in [('audit', None), ('storage.resolve_volume', self.root)]:
            mocked = patch('app.modules.analysis.deletion.' + name, return_value=value)
            mocked.start(); self.addCleanup(mocked.stop)
        patient = Patient(patient_number='DELETE-TEST', name='测试', sex='male', age=60)
        self.db.add(patient); self.db.flush()
        self.exam = Examination(patient_id=patient.id, exam_number='DELETE-EX', exam_date=date(2026,11,17),
                                modalities=['MRI'], doctor='测试', workflow={'revision': 2})
        self.db.add(self.exam); self.db.flush()
        self.user = SimpleNamespace(id=1, display_name='测试', department='', facility='')
        self.jobs = self.chain()
        self.report = self.report_for(self.jobs[-1])
        self.exam.workflow = {**self.exam.workflow, 'detection': {'outcome': 'positive',
            'prediction_job_id': self.jobs[-1].id, 'report_id': self.report.id,
            'report_revision': self.report.revision, 'workflow_revision': 2}}
        self.db.commit()

    def chain(self):
        jobs, parent = [], None
        for phase in ['segmentation', 'alignment', 'prediction']:
            job = AnalysisJob(job_no=f'JOB-TEST-{len(list(self.db.scalars(select(AnalysisJob))))}',
                patient_id=self.exam.patient_id, examination_id=self.exam.id, modality='MRI', status='succeeded',
                input_snapshot={'phase': phase, 'workflow_revision': 2, 'parent_job_id': parent},
                result={'review_status': 'confirmed'}, volume_id='v01', output_path='')
            self.db.add(job); self.db.flush(); jobs.append(job); parent = job.id
        return jobs

    def report_for(self, job=None):
        report = Report(job_id=job.id if job else None, patient_id=self.exam.patient_id,
            examination_id=self.exam.id, status='confirmed', risk_level='high', summary='旧报告',
            document={'findings': '旧影像所见', 'impression': '旧报告', 'ai_demo': True}, revision=3)
        self.db.add(report); self.db.flush()
        return report

    def delete(self, ids):
        plan = deletion_plan_many(self.db, self.exam.id, ids)[3]
        self.assertFalse(plan['blocked'])
        return delete_analyses(self.db, None, self.user, self.exam.id, ids, plan['revision'])

    def test_confirmed_and_manual_reports_reset_with_current_chain(self):
        manual = self.report_for()
        self.db.commit()
        original = self.root / 'original.nii.gz'; original.write_bytes(b'original')
        plan = deletion_plan_many(self.db, self.exam.id, [self.jobs[0].id])[3]
        self.assertTrue(plan['resets_report'])
        self.assertEqual(len(plan['reports']), 2)
        outcome = self.delete([self.jobs[0].id])
        self.assertEqual(set(outcome['job_ids']), {j.id for j in self.jobs})
        self.assertEqual(list(self.db.scalars(select(Report))), [])
        self.assertIsNone(current_report(self.db, self.exam))
        self.assertEqual(current_jobs(self.db, self.exam)[0], {})
        self.assertNotIn('detection', self.exam.workflow)
        empty = view(self.db, self.exam, None, self.user)
        self.assertFalse(empty['auto_filled'])
        self.assertEqual(empty['risk_level'], 'unknown')
        self.assertEqual(empty['document']['findings'], '')
        self.assertEqual(empty['document']['impression'], '')
        stats = summarize([self.exam], self.jobs, [], 1)
        for key in ['completed', 'confirmed_reports', 'detection_positive']:
            self.assertEqual(stats['counts'][key], 0)
        self.assertEqual(stats['risk_denominator'], 0)
        self.assertEqual(original.read_bytes(), b'original')
        again = self.delete([self.jobs[0].id])
        self.assertTrue(again['already_deleted'])

    def test_prediction_deletion_preserves_upstream_but_clears_report(self):
        self.delete([self.jobs[-1].id])
        self.assertEqual(set(current_jobs(self.db, self.exam)[0]), {'segmentation', 'alignment'})
        self.assertIsNone(current_report(self.db, self.exam))
        self.assertNotIn('detection', self.exam.workflow)

    def test_historical_deletion_keeps_new_chain_and_manual_report(self):
        new_jobs = self.chain()
        new_report = self.report_for(new_jobs[-1])
        manual = self.report_for()
        self.db.commit()
        self.assertFalse(deletion_plan_many(self.db, self.exam.id, [self.jobs[0].id])[3]['resets_report'])
        self.delete([self.jobs[0].id])
        self.assertIs(current_report(self.db, self.exam), manual)
        self.assertEqual({r.id for r in self.db.scalars(select(Report))}, {new_report.id, manual.id})
        self.assertNotIn('report_reset', self.exam.workflow)

    def test_stale_preview_and_stale_report_editor_are_rejected(self):
        plan = deletion_plan_many(self.db, self.exam.id, [self.jobs[0].id])[3]
        self.report.revision += 1
        self.db.commit()
        with self.assertRaises(HTTPException) as error:
            delete_analyses(self.db, None, self.user, self.exam.id, [self.jobs[0].id], plan['revision'])
        self.assertEqual(error.exception.status_code, 409)
        self.delete([self.jobs[0].id])
        for stale in [0, 3, 4]:
            with self.assertRaises(HTTPException):
                change_report(self.db, self.exam, None, Edit(revision=stale, action='save', document=Document()), self.user)
        revision = view(self.db, self.exam, None)['revision']
        fresh = change_report(self.db, self.exam, None, Edit(revision=revision, action='save', document=Document()), self.user)
        self.assertEqual(fresh.revision, revision + 1)
        self.assertEqual(fresh.summary, '')

    def test_active_or_archived_examination_still_blocks_deletion(self):
        self.exam.workflow = {**self.exam.workflow, 'archived_report_id': self.report.id}
        self.assertTrue(deletion_plan_many(self.db, self.exam.id, [self.jobs[0].id])[3]['blocked'])
        self.exam.workflow = {'revision': 2}
        self.jobs[-1].status = 'running'
        self.assertTrue(deletion_plan_many(self.db, self.exam.id, [self.jobs[0].id])[3]['blocked'])


if __name__ == '__main__':
    unittest.main()
