from contextlib import nullcontext
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.modules.analysis import providers
from app.modules.analysis.algorithms.segmentation import ct_runner, resident
from app.modules.analysis.contracts import AnalysisError


class ResidentSegmentationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.mri = self.root / 'mri'
        self.ct = self.root / 'ct'
        for weights in (self.ct, self.mri):
            weights.mkdir()
            (weights / 'plans.json').write_text('{}')
        self.processes = []

        def fake_process(*args, **kwargs):
            process = Mock()
            process.poll.return_value = None
            self.processes.append(process)
            return process

        opener = patch.object(resident.subprocess, 'Popen', side_effect=fake_process)
        stopper = patch('app.modules.analysis.algorithms.segmentation.provider.stop_process')
        opener.start()
        self.stop = stopper.start()
        self.addCleanup(opener.stop)
        self.addCleanup(stopper.stop)
        self.addCleanup(resident.shutdown)

    def test_modalities_share_process_and_changed_ct_weights_restart_it(self):
        self.assertFalse(resident._ensure_process(self.mri, {}, 'mri'))
        self.assertFalse(resident._ensure_process(self.ct, {}, 'ct'))
        self.assertTrue(resident._ensure_process(self.ct, {}, 'ct'))
        self.assertTrue(resident._ensure_process(self.mri, {}, 'mri'))
        self.assertEqual(len(self.processes), 1)
        (self.ct / 'plans.json').write_text('{"updated":true}')
        self.assertFalse(resident._ensure_process(self.ct, {}, 'ct'))
        self.stop.assert_called_once_with(self.processes[0])
        self.assertFalse(resident._ensure_process(self.mri, {}, 'mri'))
        self.assertEqual(len(self.processes), 2)

    def test_cancel_or_timeout_discards_child_and_next_case_reloads(self):
        for cancelled in (True, False):
            with self.subTest(cancelled=cancelled):
                self.assertFalse(resident._ensure_process(self.ct, {}, 'ct'))
                checkpoint = Mock(side_effect=AnalysisError('已取消') if cancelled else None)
                with self.assertRaisesRegex(AnalysisError, '已取消' if cancelled else '超过任务时限'):
                    resident._exchange(self.ct, self.root, self.root, modality='ct', ct_input={'series_id': 1},
                                       timeout=-1, checkpoint=checkpoint, progress=Mock())
                self.stop.assert_called_with(self.processes[-1])
                self.assertIsNone(resident._process)

    def test_ct_prewarm_and_cases_share_the_loaded_network(self):
        ct_runner._loaded_predictor.cache_clear()
        self.addCleanup(ct_runner._loaded_predictor.cache_clear)
        model = Mock(list_of_parameters=['weights'])
        with patch.object(ct_runner, '_predictor', return_value=model) as construct:
            # Use a hashable sentinel for torch.device without initializing CUDA.
            device = Mock(type='cuda')
            with patch.object(ct_runner, '_environment', return_value=nullcontext(device)):
                self.assertEqual(ct_runner.warmup(self.ct, self.root), 'cuda')
            self.assertIs(ct_runner._loaded_predictor(self.ct, device), model)
            self.assertIs(ct_runner._loaded_predictor(self.ct, device), model)
        construct.assert_called_once_with(self.ct, device)
        model.network.load_state_dict.assert_called_once_with('weights')
        model.network.to.assert_called_once_with(device)

    def test_worker_warms_each_available_modality_once(self):
        models = {'segmentation': 'mri-spec', providers.CT_SEGMENTATION: 'ct-spec'}
        settings = SimpleNamespace(model_root=self.root)
        with patch.object(providers, 'configured', return_value=models), \
                patch.object(providers, 'snapshot', return_value={'segmentation': {'artifacts': {}}}), \
                patch.object(providers, 'availability', return_value=[]), \
                patch.object(resident, '_exchange', return_value={'device': 'cpu'}) as exchange:
            resident.warm_models(settings)
            resident.warm_models(settings)
            self.assertEqual([call.kwargs['modality'] for call in exchange.call_args_list], ['mri', 'ct'])
            self.assertEqual(len(self.processes), 1)


if __name__ == '__main__':
    unittest.main()
