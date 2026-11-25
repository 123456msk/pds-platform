"""Reuse saved maps and backfill positions without replacing clinical evidence."""
from contextlib import nullcontext
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import numpy as np
import SimpleITK as sitk
from fastapi import HTTPException

from app.models import now
from app.modules.analysis import hotspots as api


class HeatmapLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.db = MagicMock()
        self.job = SimpleNamespace(id=7, volume_id='test')
        self.user = SimpleNamespace(id=1)
        self.value = {'status': 'succeeded', 'display_mode': 'heatmap', 'revision': 'map-r',
            'source_job_id': 7, 'directory': 'heatmap', 'mri_to_pet_lps': np.eye(4).tolist(),
            'review_revision': 'doctor-r', 'confirmed_at': now().isoformat(), 'candidates': []}
        self.exam = SimpleNamespace(id=1, exam_number='SYNTHETIC', workflow={'hotspots': deepcopy(self.value)})
        for target, value in [('app.modules.analysis.hotspots._exam', self.exam),
                              ('app.modules.analysis.hotspots.source_job', self.job),
                              ('app.modules.analysis.hotspots.audit', None),
                              ('app.modules.analysis.service.ensure_analysis_idle', None)]:
            patcher = patch(target, return_value=value); patcher.start(); self.addCleanup(patcher.stop)

    def test_normal_generate_reuses_successful_map_and_confirmation(self):
        with patch.object(api.run_hotspots, 'apply_async') as queued:
            result = api.generate_hotspots(1, api.Generate(source_job_id=7), None, self.user, self.db)
        queued.assert_not_called()
        self.assertEqual(result['revision'], 'map-r')
        self.assertEqual(result['review_revision'], 'doctor-r')
        self.assertEqual(self.exam.workflow['hotspots'], self.value)

    def test_only_explicit_force_replaces_map(self):
        with patch.object(api.run_hotspots, 'apply_async') as queued:
            result = api.generate_hotspots(1, api.Generate(source_job_id=7, force=True), None, self.user, self.db)
        queued.assert_called_once()
        self.assertNotEqual(result['revision'], 'map-r')
        self.assertEqual(result['status'], 'queued')

    def test_expired_generation_can_retry_without_duplicate_submission(self):
        self.exam.workflow['hotspots'].update(status='running', lease_until=(now()-timedelta(seconds=1)).isoformat())
        self.assertTrue(api.public_view(self.db, self.exam)['retry_available'])
        with patch.object(api.run_hotspots, 'apply_async') as queued:
            first = api.generate_hotspots(1, api.Generate(source_job_id=7), None, self.user, self.db)
            second = api.generate_hotspots(1, api.Generate(source_job_id=7), None, self.user, self.db)
        queued.assert_called_once()
        self.assertEqual(first['revision'], second['revision'])
        self.assertFalse(second['retry_available'])

    def test_superseded_alignment_marks_saved_map_stale(self):
        self.job.id = 8
        value = api.public_view(self.db, self.exam)
        self.assertEqual(value['status'], 'stale')
        self.assertEqual(value['source_job_id'], 7)
        self.assertEqual(value['alignment_job_id'], 8)
        self.assertTrue(value['can_generate'])

    def test_target_enqueue_is_idempotent_and_keeps_map_review(self):
        with patch.object(api.run_targets, 'apply_async') as queued:
            first = api.prepare_targets(1, api.LocateTargets(revision='map-r'), None, self.user, self.db)
            second = api.prepare_targets(1, api.LocateTargets(revision='map-r'), None, self.user, self.db)
        queued.assert_called_once()
        self.assertEqual(first['targets_revision'], second['targets_revision'])
        self.assertEqual(second['revision'], 'map-r')
        self.assertEqual(second['review_revision'], 'doctor-r')
        self.assertEqual(second['status'], 'succeeded')

    def test_empty_target_result_is_finished_not_requeued(self):
        self.exam.workflow['hotspots'].update(targets=[], targets_status='ready')
        with patch.object(api.run_targets, 'apply_async') as queued:
            result = api.prepare_targets(1, api.LocateTargets(revision='map-r'), None, self.user, self.db)
        queued.assert_not_called()
        self.assertEqual(result['targets_status'], 'ready')

    def test_expired_target_lease_can_retry_without_rebuilding_heatmap(self):
        self.exam.workflow['hotspots'].update(targets_status='running', targets_revision='expired',
            targets_lease_until=(now()-timedelta(seconds=1)).isoformat())
        self.assertEqual(api.public_view(self.db, self.exam)['targets_status'], 'failed')
        with patch.object(api.run_targets, 'apply_async') as queued:
            result = api.prepare_targets(1, api.LocateTargets(revision='map-r'), None, self.user, self.db)
        queued.assert_called_once()
        self.assertNotEqual(result['targets_revision'], 'expired')
        self.assertEqual(result['revision'], 'map-r')

    def test_archived_or_stale_map_rejects_target_mutation(self):
        with self.assertRaises(HTTPException):
            api.prepare_targets(1, api.LocateTargets(revision='other-map'), None, self.user, self.db)
        self.exam.workflow['archived_report_id'] = 4
        with self.assertRaises(HTTPException):
            api.prepare_targets(1, api.LocateTargets(revision='map-r'), None, self.user, self.db)

    def run_saved_task(self, effect):
        self.exam.workflow['hotspots'].update(targets_status='pending', targets_revision='positions-r')
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); directory = root/'heatmap'; directory.mkdir()
            image = sitk.GetImageFromArray(np.ones((3, 4, 5), dtype=np.float64))
            sitk.WriteImage(image, str(directory/'heatmap.nii'))
            sitk.WriteImage(sitk.Cast(image, sitk.sitkUInt8), str(directory/'heatmap-support.nii'))
            with patch.object(api.task_runtime, 'session', return_value=nullcontext(self.db)), \
                 patch.object(api.storage, 'absolute_path', return_value=directory), \
                 patch.object(api, '_root', return_value=root), \
                 patch.object(api, '_compute', side_effect=AssertionError('map must not be rebuilt')), \
                 patch.object(api, 'locate_targets', side_effect=effect):
                api.run_targets.run(1, 'map-r', 'positions-r')

    def test_backfill_keeps_heatmap_and_doctor_review_revisions(self):
        targets = [{'id': 'T01', 'slice': 1, 'mri_index': [2, 2, 1]}]
        self.run_saved_task(lambda *args: targets)
        value = self.exam.workflow['hotspots']
        self.assertEqual(value['targets'], targets)
        self.assertEqual(value['targets_status'], 'ready')
        self.assertEqual(value['mri_size'], [5, 4, 3])
        self.assertEqual(value['revision'], 'map-r')
        self.assertEqual(value['review_revision'], 'doctor-r')

    def test_failed_position_task_does_not_fail_or_delete_saved_map(self):
        self.run_saved_task(ValueError('synthetic position failure'))
        value = self.exam.workflow['hotspots']
        self.assertEqual(value['status'], 'succeeded')
        self.assertEqual(value['targets_status'], 'failed')
        self.assertEqual(value['revision'], 'map-r')

    def test_late_positions_cannot_attach_to_replaced_map(self):
        def replace(*args):
            self.exam.workflow['hotspots'] = {**self.value, 'revision': 'new-map'}
            return [{'id': 'T01'}]
        self.run_saved_task(replace)
        self.assertEqual(self.exam.workflow['hotspots']['revision'], 'new-map')
        self.assertNotIn('targets', self.exam.workflow['hotspots'])


if __name__ == '__main__':
    unittest.main()
