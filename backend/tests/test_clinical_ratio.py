import json
import unittest
from datetime import date

from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.models import Base, Examination, Patient
from app.modules.analysis.schemas import ClinicalInput
from app.modules.analysis.workflow import update_clinical
from app.modules.reports.editor import context as report_context


class ClinicalRatioTests(unittest.TestCase):
    def test_json_validates_exact_bounds_and_keeps_decimal_places(self):
        for ratio in (0, 1, 0.16, None, '.05', '0.16000', '0.' + '9' * 500, '1e-3000'):
            with self.subTest(ratio=ratio):
                submitted = ClinicalInput.model_validate_json(json.dumps({'ft_psa': ratio}))
                self.assertEqual(json.loads(submitted.model_dump_json())['ft_psa'], ratio)
        for ratio in ('1.' + '0' * 99 + '1', -0.01, 'NaN', 'Infinity', '0x01', '1_0', '.'):
            with self.subTest(ratio=ratio), self.assertRaises(ValidationError):
                ClinicalInput.model_validate({'ft_psa': ratio})

    def test_storage_report_and_clinical_revision(self):
        engine = create_engine('sqlite://')
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        with Session(engine) as db:
            exam = Examination(patient=Patient(name='Test', patient_number='PT-1'), exam_number='EX-1',
                               exam_date=date.today(), modalities=[], doctor='Test',
                               workflow={'clinical': {'psa': 5.2, 'ft_psa': 0.16}, 'clinical_revision': 4})
            db.add(exam)
            db.commit()
            eid = exam.id
        for ratio, revision in [('0.16000', 4), ('0.1600000000000000000001', 5), (None, 6)]:
            with Session(engine) as db:
                update_clinical(db.get(Examination, eid), ClinicalInput(ft_psa=ratio))
                db.commit()
            with Session(engine) as db:
                exam = db.get(Examination, eid)
                self.assertEqual(exam.workflow['clinical'], {'psa': 5.2, 'ft_psa': ratio})
                self.assertEqual(exam.workflow['clinical_revision'], revision)
                self.assertEqual(report_context(db, exam)['ft_psa'], ratio)
