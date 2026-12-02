"""Exercise the one-click controller without dispatching models or touching a patient."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import HTTPException

from app.models import User, now
from app.modules.analysis import one_click, providers
from app.modules.imaging.spatial import CONTRACT_VERSION


class OneClickTests(unittest.TestCase):
    def setUp(self):
        self.exam = SimpleNamespace(id=22, exam_number='EX-TEST', workflow={})
        self.user = SimpleNamespace(id=4, roles=['doctor'], active=True)
        self.db = Mock(info={})
        self.jobs = {}
        self.chain = {}
        self.models = {phase: next(iter(providers.REGISTRY[phase]))
                       for phase in ('segmentation', 'alignment', 'prediction')}
        self.mock('workflow.examination', return_value=self.exam)
        self.mock('workflow.current_jobs', return_value=(self.chain, []))
        self.mock('workflow.choices', return_value=([], {}, []))
        self.mock('one_click.audit')
        self.mock('service.ensure_analysis_idle')
        self.dispatch = self.mock('one_click.advance.apply_async')
        self.db.get.side_effect = lambda kind, key: self.user if kind == User else self.jobs.get(key)
        self.report = SimpleNamespace(id=31)
        self.enterContext(patch('app.modules.reports.editor.current_report', return_value=self.report))
        self.sync = self.enterContext(patch('app.modules.reports.editor.sync_analysis_draft', return_value=self.report))

    def mock(self, name, **kwargs):
        return self.enterContext(patch('app.modules.analysis.' + name, **kwargs))

    def submit(self):
        return one_click.start(self.db, self.exam.id, self.models, self.user, Mock())

    def tick(self):
        return one_click._advance_once(self.db, self.exam.id, self.exam.workflow['one_click']['id'])

    def add_job(self, phase, status='succeeded'):
        job = SimpleNamespace(id=len(self.jobs)+1, status=status, error='', stage=phase,
            created_at=now(), celery_task_id='enqueued',
            provider_snapshot={phase: {'id': self.models[phase], 'version': '1.0.0'}},
            input_snapshot={'spatial_contract': CONTRACT_VERSION},
            result={'ct_segmentation': True, 'ct_localization': {'ok': True}, 'mri_localization': {'ok': True}})
        self.jobs[job.id] = self.chain[phase] = job
        if phase == 'alignment':
            job.result.update(alignment_method='centroid_translation', alignment=[
                {'kind': kind, 'masks': {'wg': 'wg', 'tz': 'tz', 'pz': 'pz'}} for kind in ('t2w', 'ct', 'pet')],
                mapped_mask_ranges={kind: {'order': 'head_to_foot', 'index_base': 1, 'start': 1, 'end': 2}
                                    for kind in ('ct', 'pet')})
        return job

    def test_new_workflow_progresses_and_duplicate_click_reuses_result(self):
        flow = self.submit()
        self.assertEqual(self.submit()['id'], flow['id'])
        self.dispatch.assert_called_once()
        calls = []
        def queue_stage(eid, payload, settings, user, db, flow_id):
            self.assertEqual(payload.provider_id, self.models[payload.phase])
            self.assertEqual(flow_id, flow['id'])
            calls.append(payload.phase)
            job = self.add_job(payload.phase, 'queued')
            one_click._save(self.exam, self.exam.workflow['one_click'], job_id=job.id)
        self.mock('workflow.submit_stage', side_effect=queue_stage)
        for phase in self.models:
            self.assertTrue(self.tick())
            self.assertEqual(calls[-1], phase)
            self.assertTrue(self.tick())
            self.chain[phase].status = 'succeeded'
        self.assertEqual(calls, list(self.models))
        with patch('app.modules.analysis.hotspots.queue_heatmap') as generate:
            self.assertTrue(self.tick())
            self.assertEqual(generate.call_args.args[1].source_job_id, self.chain['alignment'].id)
        heatmap = {'revision': 'h1', 'display_mode': 'heatmap', 'status': 'succeeded',
                   'source_job_id': self.chain['alignment'].id}
        self.exam.workflow['hotspots'] = heatmap
        with patch('app.modules.analysis.hotspots.queue_targets') as locate:
            self.assertTrue(self.tick())
            self.assertEqual(locate.call_args.args[1].revision, 'h1')
        heatmap.update(targets_status='ready', targets=[], targets_revision='t1')
        self.assertFalse(self.tick())
        self.sync.assert_called_once()
        self.assertEqual(self.submit(), dict(id=flow['id'], status='succeeded', phase='report', report_id=31))
        self.dispatch.assert_called_once()
        heatmap['targets_revision'] = 't2'
        self.assertIsNone(one_click.visible_flow(self.exam, self.chain, self.report))
        self.assertNotEqual(self.submit()['id'], flow['id'])

    def test_no_queue_until_pet_ct_reference_is_known(self):
        rows = [{'id': 1, 'geometry': {'reference_id': ''}}, {'id': 2, 'geometry': {'reference_id': ''}}]
        self.mock('workflow.choices', return_value=(rows, {'ct': 1, 'pet': 2}, []))
        with self.assertRaises(HTTPException) as error:
            self.submit()
        self.assertEqual(error.exception.status_code, 409)
        self.assertIn('共同坐标系', error.exception.detail)
        self.dispatch.assert_not_called()
        for row in rows:
            row['geometry']['reference_id'] = 'dicom:test'
        self.assertEqual(self.submit()['status'], 'queued')

    def test_failure_observes_submitted_job_even_when_manual_chain_falls_back(self):
        flow = self.submit()
        self.add_job('segmentation')
        failed = self.add_job('alignment', 'failed')
        failed.error = '对齐失败'
        self.add_job('alignment')  # current_jobs can return a different successful version
        one_click._save(self.exam, self.exam.workflow['one_click'], phase='alignment', job_id=failed.id)
        with self.assertRaisesRegex(ValueError, '对齐失败'):
            self.tick()
        self.exam.workflow['one_click'].update(status='failed', error=failed.error)
        retry = self.submit()
        self.assertNotEqual(flow['id'], retry['id'])
        with patch('app.modules.analysis.workflow.submit_stage') as submit:
            self.tick()
            self.assertEqual(submit.call_args.args[1].phase, 'prediction')

    def test_retry_target_location_preserves_heatmap(self):
        self.submit()
        for phase in self.models:
            self.add_job(phase)
        self.exam.workflow['hotspots'] = {'revision': 'h1', 'status': 'succeeded', 'display_mode': 'heatmap',
            'source_job_id': self.chain['alignment'].id, 'targets_revision': 't1',
            'targets_status': 'failed', 'targets_error': '定位失败'}
        one_click._save(self.exam, self.exam.workflow['one_click'], phase='targets', targets_revision='t1')
        with self.assertRaisesRegex(ValueError, '定位失败'):
            self.tick()
        self.exam.workflow['one_click']['status'] = 'failed'
        self.submit()
        with patch('app.modules.analysis.hotspots.queue_heatmap') as heatmap, patch('app.modules.analysis.hotspots.queue_targets') as targets:
            self.assertTrue(self.tick())
            heatmap.assert_not_called()
            targets.assert_called_once()

    def test_old_model_and_legacy_location_trigger_correct_rerun(self):
        self.submit()
        segmentation = self.add_job('segmentation')
        segmentation.result.pop('ct_localization')
        with patch('app.modules.analysis.workflow.submit_stage') as submit:
            self.tick()
            self.assertEqual(submit.call_args.args[1].phase, 'segmentation')
        one_click._save(self.exam, self.exam.workflow['one_click'], job_id=segmentation.id)
        with self.assertRaisesRegex(ValueError, '定位参考'):
            self.tick()
        segmentation.result['ct_localization'] = {'ok': True}
        self.add_job('alignment').provider_snapshot['alignment']['version'] = 'old'
        with patch('app.modules.analysis.workflow.submit_stage') as submit:
            self.tick()
            self.assertEqual(submit.call_args.args[1].phase, 'alignment')

    def test_changed_input_or_invalid_provider_is_rejected(self):
        self.models['alignment'] = 'unregistered'
        with self.assertRaises(HTTPException):
            self.submit()
        self.dispatch.assert_not_called()
        self.models['alignment'] = next(iter(providers.REGISTRY['alignment']))
        self.submit()
        original = self.models.copy()
        self.assertRaises(HTTPException, one_click.start, self.db, self.exam.id,
            {**original, 'prediction': 'different-selection'}, self.user, Mock())
        self.assertEqual(self.exam.workflow['one_click']['models'], original)
        self.exam.workflow['revision'] = 3
        with self.assertRaisesRegex(ValueError, '核查'):
            self.tick()
        self.sync.assert_not_called()

    def test_cosmetic_version_requires_all_model_files_and_ct_reference(self):
        stages = ('segmentation', providers.CT_SEGMENTATION, 'localization')
        expected = {stage: {'id': next(iter(providers.REGISTRY[stage])), 'version': '1.0.0', 'configuration': {},
            'spatial_contract': CONTRACT_VERSION, 'output_masks': ['wg'], 'artifacts': {'weights': 'sha-' + stage}}
                    for stage in stages}
        saved = {stage: {**identity, 'version': '1.0.0' if stage == providers.CT_SEGMENTATION else '3.0.0'}
                 for stage, identity in expected.items()}
        settings = Mock(segmentation_provider=self.models['segmentation'], prediction_provider=self.models['prediction'],
            alignment_provider=self.models['alignment'], localization_provider='manual_slice_range_v1')
        job = self.add_job('segmentation')
        job.provider_snapshot = saved
        with patch.object(providers, 'snapshot', return_value=expected), patch.object(providers, 'availability', return_value=[]), patch.object(one_click.task_runtime, 'settings', return_value=settings):
            self.assertTrue(one_click._matches_job('segmentation', job, self.models))
            saved['segmentation']['artifacts'] = {'weights': 'different'}
            self.assertFalse(one_click._matches_job('segmentation', job, self.models))
            saved['segmentation']['artifacts'] = expected['segmentation']['artifacts']
            saved.pop(providers.CT_SEGMENTATION)
            self.assertFalse(one_click._matches_job('segmentation', job, self.models))

    def test_all_imported_modalities_need_coverage_before_alignment_reuse(self):
        job = self.add_job('alignment')
        self.assertTrue(one_click._matches_job('alignment', job, self.models))
        job.input_snapshot['dwi_series_id'] = 7
        self.assertFalse(one_click._matches_job('alignment', job, self.models))
        job.result['alignment'].append({'kind': 'dwi', 'masks': {'wg': 'wg', 'tz': 'tz', 'pz': 'pz'}})
        self.assertFalse(one_click._matches_job('alignment', job, self.models))
        job.result['mapped_mask_ranges']['dwi'] = job.result['mapped_mask_ranges']['pet']
        self.assertTrue(one_click._matches_job('alignment', job, self.models))
