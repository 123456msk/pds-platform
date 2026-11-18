"""Synthetic-only regressions: run python -m unittest discover -s backend/tests."""
from datetime import date
import gzip
from io import BytesIO
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

import nibabel as nib
import numpy as np
from fastapi import HTTPException
from starlette.requests import Request
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.models import Base, Patient, Examination
from app.modules.reading.streaming import slice_response
from app.modules.reports.editor import Document, Edit, change_report, view


def request(**params):
    return Request({'type': 'http', 'method': 'GET', 'path': '/', 'query_string': urlencode(params).encode(), 'headers': []})


class StreamingTests(unittest.TestCase):
    def test_lossless_planes_and_versions(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, PDS_READING_CACHE=str(Path(directory) / 'cache')):
            for dtype in ['uint8', 'int16', 'uint16', 'int32', 'uint32', 'float32', 'float64']:
                for endian in ['<', '>']:
                    values = np.arange(5*7*9*2).reshape((5,7,9,2), order='F').astype(np.dtype(dtype).newbyteorder(endian))
                    if dtype == 'float64': values += .123456789012
                    image = nib.Nifti1Image(values, np.diag([-1.2, -2.5, -3.7, 1]), dtype=values.dtype)
                    image.header.set_slope_inter(1.5, -7)
                    image.header.set_xyzt_units('mm')
                    path = Path(directory) / f'{dtype}-{ord(endian)}.nii.gz'
                    nib.save(image, path)
                    original = path.read_bytes()
                    full = gzip.decompress(original)
                    header = slice_response(path, request(reading='header'))
                    self.assertEqual(header.body, full[:544])
                    self.assertEqual(int(header.headers['X-Nifti-Size']), len(full))
                    revision = header.headers['X-Nifti-Revision']
                    proxy = nib.load(path).dataobj
                    raw = np.ndarray(proxy.shape, dtype=proxy.dtype, buffer=full, offset=proxy.offset, order='F')
                    for axis in range(3):
                        for index in [0, 2, values.shape[axis]-1]:
                            for frame in [0,1]:
                                selection = [slice(None)] * 4; selection[axis] = index; selection[3] = frame
                                response = slice_response(path, request(reading='plane', revision=revision, axis=axis, index=index, frame=frame))
                                self.assertEqual(response.body, raw[tuple(selection)].tobytes(order='F'))
                    self.assertEqual(path.read_bytes(), original)
                    with self.assertRaises(HTTPException) as error:
                        slice_response(path, request(reading='plane', revision='stale'))
                    self.assertEqual(error.exception.status_code, 409)
                    with self.assertRaises(HTTPException):
                        slice_response(path, request(reading='plane', revision=revision, axis=3))
                    with self.assertRaises(HTTPException):
                        slice_response(path, request(reading='range', revision=revision, start=0, end=len(full)+1))


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://')
        Base.metadata.create_all(self.engine)
        self.db = Session(self.engine)
        patient = Patient(patient_number='TEST-001', name='测试患者', sex='male', age=65)
        self.db.add(patient); self.db.flush()
        self.exam = Examination(patient_id=patient.id, exam_number='TEST-EX-001', exam_date=date(2026,11,17), modalities=['MRI'], doctor='测试医生')
        self.db.add(self.exam); self.db.flush()
        self.author = SimpleNamespace(id=1, display_name='测试报告医师')
        self.reviewer = SimpleNamespace(id=2, display_name='测试审核医师')
        self.document = Document(facility='测试医院', department='影像科', record_number='TEST-001', examination_item='MRI', technique='测试扫描方法', findings='测试影像所见。', impression='测试诊断意见。', case_type='biopsy_recommended', decision_basis='医生结合临床资料评估需进一步明确。')

    def tearDown(self):
        self.db.close(); self.engine.dispose()

    def test_personal_completion_revision_lock_and_snapshots(self):
        report = change_report(self.db, self.exam, None, Edit(revision=0, action='save', document=self.document), self.author)
        self.db.flush()
        with self.assertRaises(HTTPException):
            change_report(self.db, self.exam, report, Edit(revision=0, action='save', document=self.document), self.author)
        change_report(self.db, self.exam, report, Edit(revision=1, action='finalize', document=self.document), self.author)
        self.assertEqual(report.status, 'confirmed')
        self.assertEqual(report.document['finalized']['id'], self.author.id)
        self.assertNotIn('reviewer', report.document)
        completed = view(self.db, self.exam, report)
        change_report(self.db, self.exam, report, Edit(revision=2, action='amend'), self.author)
        self.assertNotIn('finalized', report.document)
        self.assertEqual(report.history[-1]['before']['document']['finalized']['id'], self.author.id)
        self.exam.workflow = {'archived_report_id': report.id}
        with self.assertRaises(HTTPException):
            change_report(self.db, self.exam, report, Edit(revision=3, action='save', document=self.document), self.author)
        from app.modules.reports.pdf import render_report
        from pypdf import PdfReader
        pdf = render_report(completed)
        text = '\n'.join(page.extract_text() for page in PdfReader(BytesIO(pdf)).pages)
        self.assertIn('测试患者', text)
        self.assertIn('已完成', text)
        self.assertNotIn('审核医师', text)

    def test_required_fields(self):
        with self.assertRaises(HTTPException) as error:
            change_report(self.db,self.exam,None,Edit(revision=0,action='submit',document=Document()),self.author)
        self.assertEqual(error.exception.status_code,422)


if __name__ == '__main__':
    unittest.main()
