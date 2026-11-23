import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app.core.config import Settings
from app.modules.analysis import artifacts, providers
from app.modules.analysis.execution import ExecutionTrace
from app.modules.analysis.tasks import _publish, _publish_inputs
from app.modules.patients.dashboard import current_chain
from app.modules.analysis.contracts import AnalysisCanceled, AnalysisError, PipelineContext
from app.modules.analysis.algorithms.segmentation import resident


class TraceTests(unittest.TestCase):
    def test_measures_actual_stage_durations_without_invented_percent(self):
        clock = [10.0]
        trace = ExecutionTrace('prediction', lambda: clock[0])
        trace.update('prepare')
        clock[0] = 14.0
        trace.update('features')
        clock[0] = 20.0
        result = trace.snapshot(finished=True)
        self.assertEqual(result['stages'], [{'stage':'prepare','seconds':4}, {'stage':'features','seconds':6}])
        self.assertEqual(result['elapsed_seconds'], 10)
        self.assertEqual(result['device'], 'cpu')
        self.assertNotIn('percent', result)


class ArtifactReuseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        probe_source, probe_target = self.root / 'link-source', self.root / 'link-target'
        probe_source.write_bytes(b'probe')
        try:
            os.link(probe_source, probe_target)
            self.hard_links_available = True
        except OSError:
            self.hard_links_available = False
        finally:
            probe_source.unlink()
            probe_target.unlink(missing_ok=True)

    def test_stages_keep_one_shared_input_directory(self):
        job = self.root / 'job'
        staging = job / '.input-staging-first'
        staging.mkdir(parents=True)
        original = self.root / 'original.nii.gz'
        original.write_bytes(b'complete immutable image')
        artifacts.copy_with_digest(original, staging / 'mri.nii.gz', artifacts.sha256(original), lambda: None)
        _publish_inputs(job, staging, lambda: None)
        published = job / 'input' / 'mri.nii.gz'
        self.assertEqual(published.samefile(original), self.hard_links_available)
        for phase in ('segmentation', 'alignment', 'prediction'):
            _publish_inputs(job, job / f'.input-staging-{phase}', lambda: None)
        self.assertEqual(published.read_bytes(), original.read_bytes())

    def test_failed_publish_preserves_existing_attempt_then_new_attempt_is_added(self):
        phase = self.root / 'segmentation'
        prior = phase / 'attempt-1'
        prior.mkdir(parents=True)
        (prior / 'mask.nii.gz').write_bytes(b'old mask')
        workspace = self.root / 'work'
        workspace.mkdir()
        (workspace / 'mask.nii.gz').write_bytes(b'new mask')
        (workspace / '.internal').write_bytes(b'temporary bytes')
        attempt = phase / 'attempt-1-2-new'
        def canceled():
            self.assertFalse(attempt.exists())
            raise AnalysisCanceled('canceled')
        with self.assertRaises(AnalysisCanceled):
            _publish(workspace, attempt, canceled)
        self.assertEqual(list(phase.iterdir()), [prior])
        _publish(workspace, attempt, lambda: None)
        self.assertEqual((prior / 'mask.nii.gz').read_bytes(), b'old mask')
        self.assertEqual((attempt / 'mask.nii.gz').read_bytes(), b'new mask')
        self.assertFalse((attempt / '.internal').exists())

    def test_failed_rerun_falls_back_without_crossing_a_deletion(self):
        exam = SimpleNamespace(workflow={'revision': 1})
        def job(id, phase, status, parent=None):
            return SimpleNamespace(id=id, status=status, result={},
                input_snapshot={'phase': phase, 'workflow_revision': 1, 'parent_job_id': parent})
        segmentation = job(1, 'segmentation', 'succeeded')
        alignment = job(2, 'alignment', 'succeeded', 1)
        rerun = job(3, 'alignment', 'running', 1)
        self.assertEqual(current_chain(exam, [rerun, alignment, segmentation])['alignment'], rerun)
        rerun.status = 'failed'
        self.assertEqual(current_chain(exam, [rerun, alignment, segmentation])['alignment'], alignment)
        alignment.status = 'deleted'
        self.assertEqual(current_chain(exam, [rerun, alignment, segmentation])['alignment'], rerun)

    def test_mask_edit_requires_new_downstream_stage_version(self):
        exam = SimpleNamespace(workflow={'revision': 1})
        segmentation = SimpleNamespace(id=1, status='succeeded', result={'revision': {'id': 'new'}},
                                       input_snapshot={'phase': 'segmentation', 'workflow_revision': 1})
        alignment = SimpleNamespace(id=2, status='succeeded', result={}, input_snapshot={
            'phase': 'alignment', 'workflow_revision': 1, 'parent_job_id': 1,
        })
        self.assertEqual(current_chain(exam, [alignment, segmentation]), {'segmentation': segmentation})
        alignment.input_snapshot['parent_mask_revision'] = 'new'
        self.assertEqual(current_chain(exam, [alignment, segmentation])['alignment'], alignment)

    def test_metadata_is_copied_and_can_be_changed_independently(self):
        for name in ('manifest.json', 'features.csv', 'inference.log'):
            with self.subTest(name=name):
                source = self.root / name
                source.write_text('original metadata', encoding='utf-8')
                destination = self.root / f'copy-{name}'
                with patch.object(artifacts.os, 'link', side_effect=AssertionError('Metadata must stay independent')):
                    artifacts.reuse_artifact(source, destination)
                self.assertFalse(source.samefile(destination))
                destination.write_text('changed metadata', encoding='utf-8')
                self.assertEqual(source.read_text(encoding='utf-8'), 'original metadata')

    def test_copy_fallback_keeps_independent_files_and_cleans_checksum_failure(self):
        original = self.root / 'original.nii.gz'
        original.write_bytes(b'original image')
        target = self.root / 'copied.nii.gz'
        with patch.object(artifacts.os, 'link', side_effect=OSError('Hard links unavailable')):
            version, checksum = artifacts.copy_with_digest(original, target, artifacts.sha256(original), lambda: None)
        self.assertFalse(original.samefile(target))
        self.assertEqual(target.read_bytes(), original.read_bytes())
        self.assertEqual(version, artifacts.file_version(target))
        self.assertEqual(checksum, artifacts.sha256(original))

        for link_supported in (True, False):
            failed = self.root / f'failed-{link_supported}.nii.gz'
            with self.subTest(link_supported=link_supported):
                if link_supported:
                    with self.assertRaises(ValueError):
                        artifacts.copy_with_digest(original, failed, 'wrong checksum', lambda: None)
                else:
                    with patch.object(artifacts.os, 'link', side_effect=OSError('Hard links unavailable')):
                        with self.assertRaises(ValueError):
                            artifacts.copy_with_digest(original, failed, 'wrong checksum', lambda: None)
                self.assertFalse(failed.exists())
                self.assertEqual(original.read_bytes(), b'original image')

    def test_worker_reuses_weight_checksum_and_detects_replacement(self):
        weight = self.root / 'model.pkl'
        weight.write_bytes(b'snapshot A')
        spec = providers.REGISTRY['prediction']['pet_radiomics_gbdt_v1']
        snapshot = {'prediction': {'id': spec.id, 'version': spec.version,
            'configuration': spec.configuration, 'spatial_contract': spec.spatial_contract,
            'artifacts': {'model.pkl': artifacts.sha256(weight)}}}
        settings = Settings(model_root=self.root)
        with patch.object(providers.ProviderSpec, 'create'), patch.object(artifacts, 'sha256', wraps=artifacts.sha256) as read_digest:
            for _ in range(2):
                providers.resolve_snapshot(settings, snapshot, ['prediction'])
            read_digest.assert_called_once()
            updated = self.root / 'replacement.pkl'
            updated.write_bytes(b'snapshot B')
            updated.replace(weight)
            with self.assertRaises(AnalysisError):
                providers.resolve_snapshot(settings, snapshot, ['prediction'])
            self.assertEqual(read_digest.call_count, 2)


class ResidentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        resident._process, resident._identity = None, None
        self.processes = []
        self.respond = True
        def process(*args, **kwargs):
            def write(line):
                request = json.loads(line)
                if self.respond:
                    Path(request['response']).write_text('{"ok":true,"runtime":{"device":"cuda"}}', encoding='utf-8')
            value = SimpleNamespace(stdin=SimpleNamespace(write=write,flush=lambda:None),poll=lambda:None)
            self.processes.append(value)
            return value
        for mocked in [patch.object(resident, 'weight_identity', return_value='unchanged-stat'),
                       patch.object(resident.subprocess, 'Popen', side_effect=process),
                       patch('app.modules.analysis.algorithms.segmentation.provider.stop_process')]:
            mocked.start(); self.addCleanup(mocked.stop)
        self.addCleanup(resident.shutdown)

    def request(self, name, digest='v1', checkpoint=lambda:None):
        root = self.root/name; root.mkdir()
        return PipelineContext(root, {}, {}, self.root, checkpoint=checkpoint, model_identity={'model.pth':digest})

    def test_reuses_process_but_reloads_on_verified_hash_change_even_same_stat(self):
        for name, digest, expected in [('first','v1',False),('second','v1',True),('third','v2',False)]:
            context=self.request(name,digest)
            actual=resident.infer(context,self.root/'input',self.root,context.root/'out')
            self.assertEqual(actual, {'device': 'cuda', 'resident_reused': expected})
        self.assertEqual(len(self.processes),2)

    def test_cancellation_discards_child_and_next_task_starts_fresh(self):
        self.respond=False
        def cancel(): raise AnalysisCanceled('cancel')
        context=self.request('cancel',checkpoint=cancel)
        with self.assertRaises(AnalysisCanceled):
            resident.infer(context,self.root/'input',self.root,context.root/'out')
        self.assertIsNone(resident._process)
        self.respond=True
        context=self.request('next')
        result = resident.infer(context,self.root/'input',self.root,context.root/'out')
        self.assertFalse(result['resident_reused'])


if __name__ == '__main__': unittest.main()
