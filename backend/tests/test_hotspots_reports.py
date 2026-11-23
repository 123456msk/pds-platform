"""Synthetic geometry and report provenance checks; no patient data is modified."""
from datetime import date, timedelta
from io import BytesIO
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
import SimpleITK as sitk
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.models import Base, Patient, Examination, AnalysisJob, Report, now
from app.modules.analysis.hotspots import extract_candidates, _affine, _compute, public_view, preview, confirm_hotspots, Review
from app.modules.analysis.workflow import confirm_stage, state as workflow_state
from app.modules.reports.editor import Document, Edit, change_report, view
from app.modules.reports.ai_draft import build_draft, report_evidence_current
from app.modules.reports.pdf import render_report


def image(array, origin=(0., 0., 0.), spacing=(1., 2., 3.)):
    value = sitk.GetImageFromArray(array)
    value.SetOrigin(origin); value.SetSpacing(spacing)
    return value


class HotspotGeometryTests(unittest.TestCase):
    def test_pet_measurements_and_inverse_mapping_preserve_native_grid(self):
        pixels = np.ones((12,12,12), dtype=np.float32)
        pixels[3:5,3:5,3:5] = 20
        pixels[3,3,3] = 30
        pixels[8:10,8:10,8:10] = 15
        pixels[0,0,0] = 999  # Bright bladder/background outside prostate.
        region = np.zeros_like(pixels, dtype=np.uint8); region[1:11,1:11,1:11] = 1
        pet = image(pixels, origin=(25.,0.,0.)); wg=image(region, origin=(25.,0.,0.))
        mri = image(np.zeros_like(pixels), origin=(20.,0.,0.))
        empty=image(np.zeros_like(region), origin=(25.,0.,0.))
        matrix=np.eye(4);matrix[0,3]=5
        before=pixels.copy()
        candidates, mapped, _ = extract_candidates(pet,wg,wg,empty,mri,matrix,90,1)
        self.assertEqual(len(candidates),2)
        self.assertEqual(candidates[0]['peak_value'],30)
        self.assertEqual(candidates[0]['volume_mm3'],48)
        np.testing.assert_allclose(candidates[0]['target_lps_mm'],[23,6,9])
        np.testing.assert_allclose(candidates[0]['mri_index'],[3,3,3])
        labels=sitk.GetArrayFromImage(mapped)
        self.assertEqual(labels[3,3,3],candidates[0]['label'])
        self.assertEqual(labels[0,0,0],0)
        self.assertEqual(mapped.GetSpacing(),mri.GetSpacing())
        np.testing.assert_array_equal(sitk.GetArrayFromImage(pet),before)

    def test_uniform_or_empty_region_does_not_fabricate_targets(self):
        constant=image(np.ones((4,5,6),dtype=np.float32))
        mask=image(np.ones((4,5,6),dtype=np.uint8))
        for region in [mask,image(np.zeros((4,5,6),dtype=np.uint8))]:
            candidates,mapped,_=extract_candidates(constant,region,mask,mask,constant,np.eye(4),90,1)
            self.assertEqual(candidates,[])
            self.assertFalse(np.any(sitk.GetArrayFromImage(mapped)))

    def test_invalid_or_outside_mapping_is_not_silently_accepted(self):
        with self.assertRaises(ValueError): _affine(np.zeros((4,4)))
        pixels=np.ones((5,5,5),dtype=np.float32);pixels[2,2,2]=20
        pet=image(pixels);mask=image(np.ones_like(pixels,dtype=np.uint8))
        matrix=np.eye(4);matrix[0,3]=1000
        candidates,_,_=extract_candidates(pet,mask,mask,mask,pet,matrix,90,1)
        self.assertEqual(candidates,[])

    def test_saved_transform_chain_composes_in_correct_order_and_checks_hashes(self):
        import json
        from app.modules.analysis.artifacts import sha256
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder); (root/'alignment/transforms').mkdir(parents=True)
            pixels=np.ones((9,9,9),dtype=np.float32);pixels[3:5,3:5,3:5]=20
            mri=image(np.zeros_like(pixels),spacing=(1,1,1))
            pet=image(pixels,origin=(10,0,0),spacing=(2,2,2))
            masks=image(np.ones_like(pixels,dtype=np.uint8),origin=(10,0,0),spacing=(2,2,2))
            mri_mask=image(np.ones_like(pixels,dtype=np.uint8),spacing=(1,1,1))
            for name,value in [('mri',mri),('pet',pet),('wg',masks),('pz',masks),('tz',masks),('mri_wg',mri_mask)]:
                sitk.WriteImage(value,str(root/f'{name}.nii'))
            a=np.eye(4);a[0,3]=5
            b=np.diag([2.,2.,2.,1.])
            manifest='alignment/transforms/manifest.json'
            (root/manifest).write_text(json.dumps({'mri_to_ct_lps':a.tolist(),'ct_to_pet_lps':b.tolist()}))
            paths=['mri.nii','pet.nii','wg.nii','pz.nii','tz.nii','mri_wg.nii',manifest]
            job=SimpleNamespace(result={'alignment':[{'kind':'pet','image':'pet.nii','masks':{z:f'{z}.nii' for z in ['wg','pz','tz']}},
                {'kind':'t2w','image':'mri.nii','masks':{'wg':'mri_wg.nii'}}], 'artifacts':[{'path':p,'sha256':sha256(root/p)} for p in paths]},input_snapshot={})
            with patch('app.modules.analysis.hotspots._root',return_value=root):
                result=_compute(job,root/'output',{})
                self.assertEqual(list((root/'output').glob('*.json')), [])
                self.assertEqual(result['display_mode'],'heatmap')
                self.assertEqual(result['candidates'],[])
                np.testing.assert_allclose(result['mri_to_pet_lps'], b @ a)
                mapped=sitk.GetArrayFromImage(sitk.ReadImage(str(root/'output/heatmap.nii')))
                self.assertEqual(mapped[3,3,3],20)
                self.assertEqual(result['intensity_label'],'源 PET 摄取值')
                (root/manifest).write_text('{}')
                with self.assertRaisesRegex(ValueError,'产物已变化'):
                    _compute(job,root/'second',{})

    def test_preview_does_not_draw_excluded_targets(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            sitk.WriteImage(image(np.ones((3,4,4),dtype=np.float32),spacing=(1,1,1)),str(root/'t2w.nii'))
            labels=np.zeros((3,4,4),dtype=np.uint16);labels[1,1,1]=1
            sitk.WriteImage(image(labels,spacing=(1,1,1)),str(root/'labels.nii'))
            value={'revision':'r','directory':folder,'window':[0,2],'spacing':[1,1,1],
                'candidates':[{'id':'L01','label':1,'included':False,'suspicion':'high'}]}
            with patch('app.modules.analysis.hotspots._exam'), patch('app.modules.analysis.hotspots.result_current',return_value=value), \
                 patch('app.modules.analysis.hotspots.source_job',return_value=SimpleNamespace(volume_id='v')), \
                 patch('app.modules.analysis.hotspots._root',return_value=root), \
                 patch('app.modules.analysis.hotspots.storage.absolute_path',return_value=root):
                excluded=np.asarray(Image.open(BytesIO(preview(1,1,'r',.5,'',None,None).body)))
                self.assertTrue(np.all(excluded[:,:,0]==excluded[:,:,1]))
                value['candidates'][0]['included']=True
                included=np.asarray(Image.open(BytesIO(preview(1,1,'r',.5,'',None,None).body)))
                self.assertTrue(np.any(included[:,:,0]!=included[:,:,1]))


class ReportEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.engine=create_engine('sqlite://');Base.metadata.create_all(self.engine)
        self.db=Session(self.engine);self.addCleanup(self.engine.dispose);self.addCleanup(self.db.close)
        patient=Patient(patient_number='SYNTHETIC',name='测试患者',sex='male',age=60)
        self.db.add(patient);self.db.flush()
        self.exam=Examination(patient_id=patient.id,exam_number='TEST-REPORT',exam_date=date(2026,11,17),modalities=['MRI','PET'],doctor='测试',workflow={})
        self.db.add(self.exam);self.db.flush()
        self.user=SimpleNamespace(id=1,display_name='测试医生',facility='测试医院',department='泌尿外科')

    def test_workflow_projection_preserves_chain_and_leaves_execution_inputs_intact(self):
        from app.modules.analysis.workflow import current_jobs
        segmentation, alignment, _ = self.linked_report()
        geometry = {'affine_lps': [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]]}
        alignment.input_snapshot = {**alignment.input_snapshot, 'spatial_contract': 'canonical-lpi-mm-v3',
            'series': {'t2w': {'model_input_metadata': {'geometry': geometry},
                                'source_instances': ['synthetic-instance' * 30] * 1000}}}
        self.db.commit()
        full, full_jobs = current_jobs(self.db, self.exam)
        compact, compact_jobs = current_jobs(self.db, self.exam, summaries=True)
        self.assertEqual({phase: job.id for phase, job in compact.items()},
                         {phase: job.id for phase, job in full.items()})
        self.assertEqual([job.id for job in compact_jobs], [job.id for job in full_jobs])
        self.assertEqual(compact['alignment'].input_snapshot['series']['t2w']['model_input_metadata']['geometry'], geometry)
        self.assertNotIn('source_instances', compact['alignment'].input_snapshot['series']['t2w'])
        self.assertEqual(len(full['alignment'].input_snapshot['series']['t2w']['source_instances']), 1000)
        self.assertEqual(compact['alignment'].result, full['alignment'].result)
        alignment.status = 'deleted'
        self.db.commit()
        self.assertEqual(set(current_jobs(self.db, self.exam, summaries=True)[0]), {'segmentation'})

    def test_empty_report_has_no_example_findings_or_targets(self):
        result=view(self.db,self.exam,None,self.user)
        self.assertEqual(result['document']['findings'],'')
        self.assertEqual(result['document']['impression'],'')
        self.assertEqual(result['recommendation']['lesions'],[])
        self.assertFalse(result['auto_filled'])

    def test_finalization_requires_physician_case_and_basis(self):
        document=Document(examination_item='MRI',findings='真实影像所见',impression='需进一步明确')
        with self.assertRaises(HTTPException):
            change_report(self.db,self.exam,None,Edit(revision=0,action='finalize',document=document),self.user)
        self.db.rollback()

    def test_changed_hotspot_review_invalidates_report_evidence(self):
        report=SimpleNamespace(document={'analysis_evidence':{'alignment_job_id':1,'hotspot_revision':'a','prediction_job_id':None}})
        with patch('app.modules.reports.ai_draft.evidence',return_value=(None,{'source_job_id':1,'review_revision':'b'})):
            self.assertFalse(report_evidence_current(self.db,self.exam,report))

    def linked_report(self):
        segmentation=AnalysisJob(job_no='JOB-HOT-SEG',patient_id=self.exam.patient_id,examination_id=self.exam.id,
            modality='MRI',status='succeeded',input_snapshot={'phase':'segmentation','workflow_revision':0,'parent_job_id':None},result={'review_status':'confirmed'})
        self.db.add(segmentation);self.db.flush()
        alignment=AnalysisJob(job_no='JOB-HOT-ALIGN',patient_id=self.exam.patient_id,examination_id=self.exam.id,
            modality='MRI',status='succeeded',input_snapshot={'phase':'alignment','workflow_revision':0,'parent_job_id':segmentation.id},result={'review_status':'confirmed'})
        self.db.add(alignment);self.db.flush()
        self.exam.workflow={'hotspots':{'source_job_id':alignment.id,'revision':'generated','review_revision':'reviewed','status':'succeeded','confirmed_at':'2026-11-17','candidates':[]}}
        report=Report(patient_id=self.exam.patient_id,examination_id=self.exam.id,status='confirmed',document={
            'analysis_evidence':{'alignment_job_id':alignment.id,'hotspot_revision':'reviewed','prediction_job_id':None}})
        self.db.add(report);self.db.commit()
        return segmentation,alignment,report

    def test_upstream_edit_invalidates_overlay_and_report(self):
        segmentation,alignment,report=self.linked_report()
        self.assertTrue(report_evidence_current(self.db,self.exam,report))
        replacement=AnalysisJob(job_no='EDIT-HOT-ALIGN',patient_id=self.exam.patient_id,examination_id=self.exam.id,
            modality='MRI',status='succeeded',input_snapshot=dict(alignment.input_snapshot),result={'review_status':'confirmed','edited_from_job_id':alignment.id})
        self.db.add(replacement);self.db.commit()
        self.assertEqual(public_view(self.db,self.exam)['status'],'stale')
        self.assertFalse(report_evidence_current(self.db,self.exam,report))
        self.assertEqual(build_draft(self.db,self.exam)['lesions'],[])

    def test_expired_background_task_is_retryable_and_confirmation_is_idempotent(self):
        _,alignment,_=self.linked_report()
        value=dict(self.exam.workflow['hotspots'])
        value.update(status='running',lease_until=(now()-timedelta(seconds=1)).isoformat())
        self.exam.workflow={'hotspots':value}
        self.assertTrue(public_view(self.db,self.exam)['retry_available'])
        value={**value,'status':'succeeded'};self.exam.workflow={'hotspots':value}
        payload=Review(revision='generated',review_revision='reviewed',source_job_id=alignment.id,registration_checked=True,candidates=[])
        with patch('app.modules.analysis.hotspots.audit') as audited:
            result=confirm_hotspots(self.exam.id,payload,None,self.user,self.db)
            self.assertEqual(result['review_revision'],'reviewed')
            audited.assert_not_called()
        with self.assertRaises(HTTPException) as caught:
            confirm_hotspots(self.exam.id,payload.model_copy(update={'review_revision':'old'}),None,self.user,self.db)
        self.assertEqual(caught.exception.status_code,409)

    def add_prediction(self,alignment):
        job=AnalysisJob(job_no='JOB-HOT-PRED',patient_id=self.exam.patient_id,examination_id=self.exam.id,
            modality='PET',status='succeeded',input_snapshot={'phase':'prediction','workflow_revision':0,'parent_job_id':alignment.id},
            result={'review_status':'confirmed','prediction':{'probability_percent':44}})
        self.db.add(job);self.db.commit();return job

    def test_prediction_change_cannot_silently_upgrade_old_report_source(self):
        _,alignment,report=self.linked_report()
        old_source=dict(report.document['analysis_evidence'])
        prediction=self.add_prediction(alignment)
        report.status='draft'
        document=Document(examination_item='MRI',findings='此前所见',impression='此前结论',hotspot_revision='reviewed',analysis_evidence=old_source)
        with self.assertRaises(HTTPException) as caught:
            change_report(self.db,self.exam,report,Edit(revision=report.revision,action='save',document=document),self.user)
        self.assertEqual(caught.exception.status_code,409)
        self.assertEqual(report.document['analysis_evidence'],old_source)
        document.analysis_evidence.prediction_job_id=prediction.id
        updated=change_report(self.db,self.exam,report,Edit(revision=report.revision,action='save',document=document),self.user)
        self.assertEqual(updated.document['analysis_evidence']['prediction_job_id'],prediction.id)

    def test_prediction_only_reference_is_persisted(self):
        _,alignment,report=self.linked_report()
        prediction=self.add_prediction(alignment)
        prediction.result={**prediction.result,'review_status':'pending'}
        self.exam.workflow={}
        draft=build_draft(self.db,self.exam)
        document=Document(examination_item='PET',analysis_evidence=draft['evidence'])
        saved=change_report(self.db,self.exam,None,Edit(revision=0,action='save',document=document),self.user)
        self.assertEqual(saved.document['analysis_evidence']['prediction_job_id'],prediction.id)
        self.assertIsNone(saved.document['analysis_evidence']['hotspot_revision'])
        self.assertEqual(saved.document['ai_result']['probability_percent'],44)

    def test_completed_legacy_prediction_is_ready_without_a_confirmation_event(self):
        _, alignment, report = self.linked_report()
        prediction = self.add_prediction(alignment)
        prediction.result = {**prediction.result, 'review_status': 'pending'}
        report.job_id = prediction.id
        report.document = {}
        readiness = {'series': [{'id': 1}], 'selected_series': {}, 'problems': [],
                     'images_reviewed': True, 'analysis_enabled': True, 'images_pending': 0, 'active_imports': 0}
        with (
            patch('app.modules.analysis.service.input_readiness', return_value=readiness),
            patch('app.modules.analysis.workflow.audit') as audited,
        ):
            workflow = workflow_state(self.db, self.exam)
            self.assertEqual(workflow['cards'][1]['status'], '已完成')
            self.assertTrue(workflow['cards'][3]['enabled'])
            result = confirm_stage(prediction.id, None, self.user, self.db)
            self.assertEqual(result['result']['review_status'], 'pending')
            audited.assert_not_called()

    def test_repeated_alignment_confirmation_reuses_the_existing_approval(self):
        _, alignment, _ = self.linked_report()
        original = dict(alignment.result)
        with (patch('app.modules.analysis.workflow.choices', return_value=([], {}, [])),
              patch('app.modules.analysis.confirmation.validate_for_confirmation') as validate,
              patch('app.modules.analysis.workflow.audit') as audited):
            result = confirm_stage(alignment.id, None, self.user, self.db)
        self.assertEqual(result['result'], original)
        validate.assert_not_called()
        audited.assert_not_called()

    def test_legacy_approval_requires_current_evidence_and_doctor_decision(self):
        _,alignment,report=self.linked_report()
        report.status='pending_review'
        with self.assertRaises(HTTPException) as caught:
            change_report(self.db,self.exam,report,Edit(revision=report.revision,action='approve'),self.user)
        self.assertEqual(caught.exception.status_code,422)
        report.document={**report.document,'case_type':'biopsy_recommended','decision_basis':'临床依据',
            'examination_item':'MRI','findings':'真实所见','impression':'需进一步明确'}
        self.add_prediction(alignment)
        with self.assertRaises(HTTPException) as caught:
            change_report(self.db,self.exam,report,Edit(revision=report.revision,action='approve'),self.user)
        self.assertEqual(caught.exception.status_code,409)

    def test_deleting_source_resets_linked_report_and_hides_hotspots(self):
        from app.modules.analysis.deletion import deletion_plan_many, delete_analyses
        segmentation,alignment,report=self.linked_report()
        with tempfile.TemporaryDirectory() as folder, patch('app.modules.analysis.deletion.storage.resolve_volume',return_value=Path(folder)), patch('app.modules.analysis.deletion.audit'):
            plan=deletion_plan_many(self.db,self.exam.id,[segmentation.id])[3]
            delete_analyses(self.db,None,self.user,self.exam.id,[segmentation.id],plan['revision'])
        self.assertIsNone(self.db.get(Report,report.id))
        self.assertEqual(public_view(self.db,self.exam)['status'],'stale')
        self.assertEqual(view(self.db,self.exam,None,self.user)['document']['findings'],'')

    def test_two_audiences_share_three_doctor_confirmed_cases(self):
        from pypdf import PdfReader
        from app.modules.reports.ai_draft import CASE_LABELS
        for case in ['malignant_without_biopsy','benign_without_biopsy','biopsy_recommended']:
            record={'status':'confirmed','revision':1,'patient':{'name':'测试患者','sex':'male','age':60,'exam_number':'TEST','exam_date':'2026-11-17'},
                'document':{'case_type':case,'facility':'测试医院','impression':'医生确认的结论','decision_basis':'临床依据',
                    'patient_summary':'请与医生讨论本次结果','recommendations':'技术坐标 LPS：12.4, 15.6, 25.1 mm',
                    'follow_up':'按医生安排复查','author':{'name':'测试医生'}}}
            for audience,label in [('doctor','医生版'),('patient','患者版')]:
                payload=render_report(record,audience)
                text='\n'.join(page.extract_text() for page in PdfReader(BytesIO(payload)).pages)
                self.assertIn(label,text)
                self.assertIn('医生确认的结论',text)
                compact=''.join(text.split())
                self.assertIn(CASE_LABELS[case],compact)
                if audience=='doctor':
                    self.assertIn('临床决策依据',compact)
                    self.assertIn('技术坐标LPS',compact)
                else:
                    self.assertIn('这次结果意味着什么',compact)
                    self.assertIn('下一步与复查随访安排',compact)
                    self.assertIn('按医生安排复查',compact)
                    self.assertNotIn('技术坐标LPS',compact)
                    expected={'malignant_without_biopsy':'不等同于病理确诊',
                        'benign_without_biopsy':'目前判断倾向良性',
                        'biopsy_recommended':'通过穿刺进一步明确组织性质'}
                    self.assertIn(expected[case],compact)
                if audience=='patient' and case=='malignant_without_biopsy':
                    self.assertIn('不等同于病理确诊',''.join(text.split()))

    def test_patient_next_steps_without_follow_up_wait_for_doctor(self):
        from pypdf import PdfReader
        record={'status':'draft','revision':1,'patient':{'name':'测试患者','sex':'male','age':60,'exam_number':'TEST','exam_date':'2026-11-17'},
            'document':{'recommendations':'技术坐标 LPS：12.4, 15.6, 25.1 mm','follow_up':''}}
        text=''.join(page.extract_text() for page in PdfReader(BytesIO(render_report(record,'patient'))).pages)
        self.assertIn('待医生安排',text)
        self.assertNotIn('技术坐标',text)


if __name__=='__main__':unittest.main()
