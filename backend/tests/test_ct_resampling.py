"""CT701 resampling preserves the nnU-Net tensors and label boundaries."""
import unittest
from functools import partial
from unittest.mock import patch

import numpy as np
import torch
from nnunetv2.preprocessing.resampling.default_resampling import resample_data_or_seg_to_shape

from app.modules.analysis.algorithms.segmentation.ct_resampling import parallel_resampler


def planned_resampler(order):
    return partial(resample_data_or_seg_to_shape, is_seg=False, order=order, order_z=0, force_separate_z=None)


class CtResamplingTests(unittest.TestCase):
    def test_cubic_input_matches_every_voxel(self):
        raw = np.random.default_rng(701).normal(size=(1, 12, 280, 286)).astype(np.float32)
        raw[:, :3, :5] = 0
        resample = planned_resampler(3)
        shape, current, target = (12, 358, 366), (2., .9765625, .9765625), (2., .763671875, .763671875)
        expected = resample(raw, shape, current, target)
        np.testing.assert_array_equal(parallel_resampler(resample)(raw, shape, current, target), expected)

    def test_linear_half_precision_logits_and_label_ties(self):
        rng = np.random.default_rng(1)
        raw = rng.integers(-15, 16, (2, 11, 432, 400)).astype(np.float16)
        raw[:, 6] = 0
        shape, current, target = (11, 338, 313), (2., .763671875, .763671875), (2., .9765625, .9765625)
        resample = planned_resampler(1)
        expected = resample(torch.from_numpy(raw), shape, current, target)
        actual = parallel_resampler(resample)(torch.from_numpy(raw), shape, current, target)
        np.testing.assert_array_equal(actual, expected)
        np.testing.assert_array_equal(actual.argmax(0), expected.argmax(0))

    def test_unsupported_scipy_and_anisotropy_use_reference(self):
        resample = planned_resampler(1)
        with patch('scipy.__version__', '0'):
            self.assertIs(parallel_resampler(resample), resample)
        raw = np.random.default_rng(2).normal(size=(1, 12, 280, 286)).astype(np.float32)
        shape, current, target = (12, 358, 366), (4., .9765625, .9765625), (4., .763671875, .763671875)
        with patch('app.modules.analysis.algorithms.segmentation.ct_resampling._resize_channel') as parallel:
            np.testing.assert_array_equal(parallel_resampler(resample)(raw, shape, current, target),
                                          resample(raw, shape, current, target))
        parallel.assert_not_called()


if __name__ == '__main__':
    unittest.main()
