import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app.core.config import Settings
from app.modules.analysis import artifacts, providers
from app.modules.analysis.execution import ExecutionTrace
from app.modules.analysis.tasks import _restore_parent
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

    def test_inherited_bytes_are_checked_during_copy_and_digest_reused_until_modified(self):
        parent = self.root / 'parent'
        parent.mkdir()
        artifact = parent / 'mask.nii.gz'
        artifact.write_bytes(b'verified mask')
        manifest = artifacts.artifact_index(parent)
        workspace = self.root / 'work'

        verified = _restore_parent(parent, workspace, manifest, lambda: None)
        with patch.object(artifacts, 'sha256', wraps=artifacts.sha256) as read_digest:
            self.assertEqual(artifacts.artifact_index(workspace, verified), manifest)
            read_digest.assert_not_called()
            (workspace / artifact.name).write_bytes(b'edited mask')
            self.assertNotEqual(artifacts.artifact_index(workspace, verified), manifest)
            read_digest.assert_called_once()
        artifact.write_bytes(b'changed upstream')
        with self.assertRaises(AnalysisError):
            _restore_parent(parent, self.root / 'retry', manifest, lambda: None)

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
                    Path(request['response']).write_text('{"ok":true}', encoding='utf-8')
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
            self.assertEqual(actual,expected)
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
        self.assertFalse(resident.infer(context,self.root/'input',self.root,context.root/'out'))


if __name__ == '__main__': unittest.main()
