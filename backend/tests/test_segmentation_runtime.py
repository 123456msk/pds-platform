"""Single-case execution must preserve nnU-Net inputs, geometry and probabilities."""
import importlib.util
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np


HAS_AI = all(importlib.util.find_spec(name) is not None for name in ('torch', 'nnunetv2'))


@unittest.skipUnless(HAS_AI, 'Requires the full AI environment')
class SegmentationRuntimeTests(unittest.TestCase):
    def setUp(self):
        import torch
        from app.modules.analysis.algorithms.segmentation.runtime import nnunet
        self.torch, self.runtime = torch, nnunet
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        patcher = patch.object(nnunet, 'nnUNet_raw', str(self.root))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.source = self.root / 'test-model' / 'ImagesTs'
        self.source.mkdir(parents=True)
        # Underscores and two channels must retain the original case identity.
        for channel in (0, 1):
            (self.source / f'case_with_underscores_{channel:04d}.nii.gz').touch()
        self.data = np.arange(48, dtype=np.float32).reshape(2, 2, 3, 4)
        self.properties = {'spacing': (3.0, .5, .5), 'sitk_stuff': {'origin': (1., 2., 3.)}}
        self.preprocessor = Mock()
        self.preprocessor.run_case.return_value = (self.data, None, self.properties)
        self.configuration = SimpleNamespace(previous_stage_name=None,
            preprocessor_class=Mock(return_value=self.preprocessor))
        self.predictor = SimpleNamespace(configuration_manager=self.configuration,
            dataset_json={'file_ending': '.nii.gz'}, plans_manager=object(),
            verbose_preprocessing=False, device=torch.device('cpu'),
            predict_logits_from_preprocessed_data=Mock(return_value=torch.ones((3, 2, 3, 4))),
            predict_from_files=Mock())
        module_class = type('TestModule', (nnunet.BaseNNUnetModule,), {'predictor': self.predictor})
        self.module = object.__new__(module_class)
        self.module.input_path, self.module.output_path = 'test-model', 'out'
        self.module.timings = {}

    def test_single_case_preserves_channels_tensor_geometry_and_probability_export(self):
        with patch.object(self.runtime, 'export_prediction_from_logits') as export:
            self.module.prediction()
        self.predictor.predict_from_files.assert_not_called()
        files = self.preprocessor.run_case.call_args.args[0]
        self.assertEqual([Path(p).name for p in files],
                         ['case_with_underscores_0000.nii.gz', 'case_with_underscores_0001.nii.gz'])
        tensor = self.predictor.predict_logits_from_preprocessed_data.call_args.args[0]
        np.testing.assert_array_equal(tensor.numpy(), self.data)
        self.assertEqual(tensor.dtype, self.torch.float32)
        self.assertTrue(tensor.is_contiguous())
        args = export.call_args.args
        self.assertIs(args[1], self.properties)
        self.assertIs(args[2], self.configuration)
        self.assertIs(args[3], self.predictor.plans_manager)
        self.assertEqual(args[5], str(self.root / 'out' / 'case_with_underscores'))
        self.assertIs(args[6], True)  # Probabilities remain part of postprocessing.

    def test_batch_keeps_existing_nnunet_execution(self):
        (self.source / 'another_case_0000.nii.gz').touch()
        with patch.object(self.runtime, 'export_prediction_from_logits') as export:
            self.module.prediction()
        self.preprocessor.run_case.assert_not_called()
        export.assert_not_called()
        options = self.predictor.predict_from_files.call_args.kwargs
        self.assertTrue(options['save_probabilities'])
        self.assertEqual(options['num_processes_preprocessing'], 2)
        self.assertEqual(options['num_processes_segmentation_export'], 2)

    def test_inference_failure_propagates_and_releases_cache_without_export(self):
        self.predictor.predict_logits_from_preprocessed_data.side_effect = RuntimeError('inference failed')
        with patch.object(self.runtime, 'export_prediction_from_logits') as export, \
                patch.object(self.runtime, 'empty_cache') as cleanup:
            with self.assertRaisesRegex(RuntimeError, 'inference failed'):
                self.module.prediction()
        export.assert_not_called()
        cleanup.assert_called_once_with(self.predictor.device)


if __name__ == '__main__':
    unittest.main()
