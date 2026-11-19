"""Continuous uptake overlays stay distinct from lesion and biopsy decisions."""
from copy import deepcopy
from io import BytesIO
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from fastapi import HTTPException
from fastapi.responses import Response
from PIL import Image
from pypdf import PdfReader

from app.modules.reports.ai_draft import build_draft, report_evidence_current
from app.modules.reports.editor import export_pdf, Document, Edit, change_report
from app.modules.reports.pdf import render_report


def heatmap_result():
    return {'display_mode': 'heatmap', 'source_job_id': 9, 'revision': 'generated',
            'review_revision': 'reviewed', 'heatmap_range': [10., 45.], 'default_slice': 7,
            'empty_signal': False, 'candidates': [], 'targets': [], 'mri_size': [96,96,16]}


def target():
    return {'id':'T01','slice':7,'mri_index':[40,45,7], 'target_lps_mm':[12.3,23.4,34.5],
        'pet_lps_mm':[22.3,23.4,34.5], 'peak_value':42.5,'volume_mm3':27,'included':True}


def sample_record():
    return {'status': 'confirmed', 'revision': 3,
            'patient': {'name': '排版测试', 'sex': 'male', 'age': 60, 'exam_number': 'SYNTHETIC', 'exam_date': '2026-11-17'},
            'document': {'facility': '测试医院', 'case_type': 'biopsy_recommended',
                         'examination_item': 'MRI / PSMA PET', 'findings': '前列腺范围内显示连续摄取分布。',
                         'impression': '需结合临床资料评估。', 'decision_basis': '医生核对检查资料。',
                         'patient_summary': '请与医生讨论检查结果。', 'follow_up': '待医生安排复查。',
                         'ai_result': {'display_mode': 'heatmap', 'lesions': []}, 'author': {'name': '测试医生'}}}


def sample_png():
    output = BytesIO()
    Image.new('RGB', (96, 96), '#19212e').save(output, format='PNG')
    return output.getvalue()


class HeatmapReportTests(unittest.TestCase):
    def test_simple_report_freezes_results_and_exports_without_decision_registration(self):
        record = sample_record()
        exam = SimpleNamespace(id=1, workflow={})
        report = SimpleNamespace(revision=1, status='draft', document={}, history=[], summary='', risk_level='unknown')
        user = SimpleNamespace(id=1, display_name='测试医生')
        generated = {'probability_percent': 0., 'prediction_at': '2026-11-18T09:05:00',
                     'targets_status': 'pending', 'display_mode': 'heatmap', 'targets': [],
                     'snapshot_token': 'current', 'evidence': {'hotspot_revision': 'generated'}}
        doc = Document(format='simple-v1', analysis_snapshot_token='old')
        db = Mock()
        db.scalar.return_value = None
        with patch('app.modules.reports.ai_draft.build_draft', return_value=generated), patch(
                'app.modules.reports.editor.context', return_value=record['patient']):
            def apply(action):
                change_report(db, exam, report, Edit(revision=report.revision, action=action, document=doc), user)
            with self.assertRaises(HTTPException) as stale:
                apply('save')
            self.assertEqual(stale.exception.status_code, 409)
            doc.analysis_snapshot_token = 'current'
            apply('save')
            with self.assertRaises(HTTPException) as pending:
                apply('finalize')
            self.assertEqual(pending.exception.status_code, 422)
            generated['targets_status'] = 'ready'
            apply('finalize')
        self.assertEqual(report.status, 'confirmed')
        record['document'] = report.document
        text = ''.join(''.join(page.extract_text().split()) for page in PdfReader(BytesIO(render_report(record))).pages)
        self.assertIn('0.00%', text)
        self.assertIn('AI分析报告', text)
        self.assertIn('靶点推荐列表', text)
        self.assertIn('本次分析未生成靶点', text)
        self.assertNotIn('医生决策依据', text)
        record['document']['ai_result']['targets'] = [target()]
        text = ''.join(''.join(page.extract_text().split()) for page in PdfReader(BytesIO(render_report(record))).pages)
        self.assertIn('T01', text)
        self.assertIn('42.50', text)

    def test_generated_heatmap_can_be_referenced_before_any_review(self):
        result = {**heatmap_result(), 'status': 'succeeded', 'review_revision': None}
        with patch('app.modules.analysis.workflow.current_jobs', return_value=({}, {})), \
             patch('app.modules.analysis.hotspots.result_current', return_value=result):
            draft = build_draft(None, None)
            self.assertEqual(draft['evidence']['hotspot_revision'], 'generated')
            self.assertNotIn('位置已经医生核对', draft['suggestions']['findings'])
            report = SimpleNamespace(document={'analysis_evidence': draft['evidence']})
            self.assertTrue(report_evidence_current(None, None, report))
            result['revision'] = 'replacement'
            self.assertFalse(report_evidence_current(None, None, report))

    def test_heatmap_never_reuses_candidate_grades_or_fabricates_lesions(self):
        result = heatmap_result()
        result['candidates'] = [{'id': 'L01', 'included': True, 'suspicion': 'high'}]
        with patch('app.modules.reports.ai_draft.evidence', return_value=(None, result)):
            draft = build_draft(None, None)
        self.assertEqual(draft['display_mode'], 'heatmap')
        self.assertEqual(draft['lesions'], [])
        self.assertEqual(draft['lesion_count'], 0)
        self.assertEqual(draft['recommended_case'], 'unselected')
        self.assertIn('连续热力图', draft['suggestions']['findings'])
        self.assertNotIn('L01', draft['suggestions']['findings'])
        self.assertEqual(draft['suggestions']['recommendations'], '')
        self.assertEqual(draft['evidence']['hotspot_revision'], 'reviewed')
        draft['heatmap']['range'][0] = -100
        self.assertEqual(result['heatmap_range'], [10., 45.])

    def test_empty_signal_is_not_reported_as_no_lesion(self):
        result = {**heatmap_result(), 'empty_signal': True}
        with patch('app.modules.reports.ai_draft.evidence', return_value=(None, result)):
            draft = build_draft(None, None)
        self.assertIn('不代表排除病变', draft['suggestions']['findings'])
        self.assertEqual(draft['recommended_case'], 'unselected')

    def test_export_includes_current_heatmap_even_without_candidates(self):
        result = heatmap_result()
        report = SimpleNamespace(revision=3, document={'analysis_evidence': {'hotspot_revision': 'reviewed'}})
        with patch('app.modules.reports.editor.examination', return_value=SimpleNamespace(exam_number='TEST')), \
             patch('app.modules.reports.editor.current_report', return_value=report), \
             patch('app.modules.reports.editor.view', return_value=sample_record()), \
             patch('app.modules.reports.editor.audit'), \
             patch('app.modules.reports.ai_draft.report_evidence_current', return_value=True), \
             patch('app.modules.analysis.hotspots.result_current', return_value=result), \
             patch('app.modules.analysis.hotspots.preview', return_value=Response(sample_png())) as preview, \
             patch('app.modules.reports.pdf.render_report', return_value=b'%PDF-test') as render:
            response = export_pdf(1, None, revision=3, audience='doctor', user=None, db=Mock())
        self.assertEqual(response.body, b'%PDF-test')
        self.assertEqual(preview.call_args.args[:5], (1, 7, 'generated', .5, ''))
        descriptor, png = render.call_args.kwargs['target_images'][0]
        self.assertEqual(descriptor['display_mode'], 'heatmap')
        self.assertEqual(descriptor['slice'], 7)
        self.assertEqual(descriptor['heatmap_range'], [10., 45.])
        self.assertNotIn('id', descriptor)
        self.assertTrue(png.startswith(b'\x89PNG'))
        self.assertFalse(preview.call_args.kwargs['markers'])

    def test_heatmap_locations_are_separate_from_lesion_grades(self):
        result={**heatmap_result(),'targets':[target()]}
        with patch('app.modules.reports.ai_draft.evidence',return_value=(None,result)):
            draft=build_draft(None,None)
        self.assertEqual(draft['targets'][0]['id'],'T01')
        self.assertEqual(draft['lesions'],[])
        self.assertEqual(draft['recommended_case'],'unselected')
        self.assertNotIn('suspicion',draft['targets'][0])
        draft['targets'][0]['target_lps_mm'][0]=-100
        self.assertEqual(result['targets'][0]['target_lps_mm'][0],12.3)

    def test_existing_report_adopts_backfilled_positions_only_on_explicit_reference(self):
        old=heatmap_result()
        with patch('app.modules.reports.ai_draft.evidence',return_value=(None,old)):
            prior=build_draft(None,None)
        current={**old,'targets':[target()]}
        with patch('app.modules.reports.ai_draft.evidence',return_value=(None,current)):
            generated=build_draft(None,None)
        report=SimpleNamespace(revision=3,status='draft',document={'analysis_evidence':prior['evidence'],
            'analysis_snapshot_token':prior['snapshot_token'],'ai_result':deepcopy(prior)},history=[],summary='',risk_level='unknown')
        exam=SimpleNamespace(workflow={})
        user=SimpleNamespace(id=1,display_name='测试医生')
        doc=Document(analysis_evidence=prior['evidence'],analysis_snapshot_token=prior['snapshot_token'])
        with patch('app.modules.reports.ai_draft.build_draft',return_value=generated), \
             patch('app.modules.reports.editor.context',return_value={}):
            change_report(Mock(),exam,report,Edit(revision=3,action='save',document=doc),user)
            self.assertEqual(report.document['ai_result']['targets'],[])
            self.assertEqual(report.document['analysis_snapshot_token'],prior['snapshot_token'])
            doc.analysis_snapshot_token=generated['snapshot_token']
            change_report(Mock(),exam,report,Edit(revision=4,action='save',document=doc),user)
        self.assertEqual(report.document['ai_result']['targets'],[target()])

    def test_old_report_export_does_not_acquire_current_markers(self):
        result={**heatmap_result(),'targets':[target()]}
        report=SimpleNamespace(revision=3,document={'analysis_evidence':{'hotspot_revision':'reviewed'},
            'ai_result':{'display_mode':'heatmap','heatmap':{'range':[10,45],'default_slice':7},'targets':[]}})
        with patch('app.modules.reports.editor.examination',return_value=SimpleNamespace(exam_number='TEST')), \
             patch('app.modules.reports.editor.current_report',return_value=report), \
             patch('app.modules.reports.editor.view',return_value=sample_record()), \
             patch('app.modules.reports.editor.audit'), \
             patch('app.modules.reports.ai_draft.report_evidence_current',return_value=True), \
             patch('app.modules.analysis.hotspots.result_current',return_value=result), \
             patch('app.modules.analysis.hotspots.preview',return_value=Response(sample_png())) as preview, \
             patch('app.modules.reports.pdf.render_report',return_value=b'%PDF-test') as render:
            export_pdf(1,None,revision=3,audience='doctor',user=None,db=Mock())
        self.assertFalse(preview.call_args.kwargs['markers'])
        self.assertNotIn('target_id',render.call_args.kwargs['target_images'][0][0])

    def test_pdf_target_table_is_doctor_only(self):
        record=sample_record();record['document']['ai_result']['targets']=[target()]
        for audience in ['doctor','patient']:
            payload=render_report(record,audience)
            text=''.join(''.join(page.extract_text().split()) for page in PdfReader(BytesIO(payload)).pages)
            if audience=='doctor':
                self.assertIn('热力图靶点位置',text)
                self.assertIn('T01',text)
                self.assertIn('12.3',text)
                self.assertIn('映射摄取值',text)
            else:
                self.assertNotIn('T01',text)
                self.assertNotIn('12.3',text)

    def test_export_markers_use_saved_positions_not_newly_added_targets(self):
        import numpy as np
        result={**heatmap_result(),'targets':[{**target(),'mri_index':[88,88,7]},
            {**target(),'id':'T02','mri_index':[70,70,7]}]}
        report=SimpleNamespace(revision=3,document={'analysis_evidence':{'hotspot_revision':'reviewed'},
            'ai_result':{'display_mode':'heatmap','heatmap':{'range':[10,45],'default_slice':7,'size':[96,96,16]},
                         'targets':[target()]}})
        with patch('app.modules.reports.editor.examination',return_value=SimpleNamespace(exam_number='TEST')), \
             patch('app.modules.reports.editor.current_report',return_value=report), \
             patch('app.modules.reports.editor.view',return_value=sample_record()), \
             patch('app.modules.reports.editor.audit'), \
             patch('app.modules.reports.ai_draft.report_evidence_current',return_value=True), \
             patch('app.modules.analysis.hotspots.result_current',return_value=result), \
             patch('app.modules.analysis.hotspots.preview',return_value=Response(sample_png())) as preview, \
             patch('app.modules.analysis.heatmap_targets.render_target_markers',return_value=np.zeros((96,96,3),dtype=np.uint8)) as markers, \
             patch('app.modules.reports.pdf.render_report',return_value=b'%PDF-test') as render:
            export_pdf(1,None,revision=3,audience='doctor',user=None,db=Mock())
        self.assertFalse(preview.call_args.kwargs['markers'])
        self.assertEqual(len(markers.call_args.args[1]),1)
        self.assertEqual(markers.call_args.args[1][0]['mri_index'],[40.,45.,7])
        self.assertEqual(markers.call_args.args[3],'T01')
        self.assertEqual(render.call_args.kwargs['target_images'][0][0]['target_id'],'T01')

    def test_stale_heatmap_report_still_blocks_export(self):
        report = SimpleNamespace(revision=3, document={'analysis_evidence': {'hotspot_revision': 'reviewed'}})
        with patch('app.modules.reports.editor.examination'), \
             patch('app.modules.reports.editor.current_report', return_value=report), \
             patch('app.modules.reports.ai_draft.report_evidence_current', return_value=False), \
             patch('app.modules.analysis.hotspots.preview') as preview:
            with self.assertRaises(HTTPException) as caught:
                export_pdf(1, None, revision=3, audience='doctor', user=None, db=Mock())
        self.assertEqual(caught.exception.status_code, 409)
        preview.assert_not_called()

    def test_both_pdf_versions_describe_uptake_without_target_ids(self):
        for audience in ['doctor', 'patient']:
            descriptor = {'display_mode': 'heatmap', 'slice': 7, 'heatmap_range': [10., 45.]}
            data = render_report(sample_record(), audience, [(descriptor, sample_png())])
            text = ''.join(''.join(page.extract_text().split()) for page in PdfReader(BytesIO(data)).pages)
            self.assertIn('PSMA摄取热力图', text)
            self.assertIn('前列腺Mask内摄取分布', text)
            self.assertIn('第8层', text)
            self.assertIn('10至45', text)
            self.assertIn('未换算为SUV', text)
            self.assertNotIn('已核对靶点', text)
            self.assertNotIn('L01', text)
            self.assertNotIn('热点定位图', text)

    def test_legacy_candidate_pdf_remains_readable(self):
        record = deepcopy(sample_record())
        target = {'id': 'L01', 'slice': 7, 'location': '外周带', 'suspicion_label': '待评估',
                  'volume_mm3': 25, 'target_lps_mm': [10., 20., 30.]}
        record['document']['ai_result'] = {'lesions': [target]}
        data = render_report(record, 'doctor', [(target, sample_png())])
        text = ''.join(''.join(page.extract_text().split()) for page in PdfReader(BytesIO(data)).pages)
        self.assertIn('已核对靶点', text)
        self.assertIn('L01', text)


if __name__ == '__main__':
    unittest.main()
