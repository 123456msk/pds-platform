"""Accelerate the CT701 CPU resampler while preserving its interpolation."""
from concurrent.futures import ThreadPoolExecutor
from math import prod


def parallel_resampler(resample):
    from functools import partial
    import scipy
    import skimage
    from nnunetv2.preprocessing.resampling.default_resampling import resample_data_or_seg_to_shape

    # SciPy's C zoom kernel is private. Only use the tested signature and the
    # nnU-Net / scikit-image behavior on which this implementation relies.
    if scipy.__version__ != '1.16.3' or skimage.__version__ != '0.26.0':
        return resample
    if not isinstance(resample, partial) or resample.func is not resample_data_or_seg_to_shape or resample.args:
        return resample
    order = resample.keywords.get('order')
    if order not in (1, 3) or resample.keywords != {
        'is_seg': False, 'order': order, 'order_z': 0, 'force_separate_z': None,
    }:
        return resample

    import numpy as np
    import torch
    from nnunetv2.preprocessing.resampling.default_resampling import get_do_separate_z

    def resize(data, new_shape, current_spacing, new_spacing):
        if (data.shape[1] != new_shape[0] or tuple(data.shape[1:]) == tuple(new_shape)
                or prod(new_shape) < 2**20 or new_shape[0] < 4
                or get_do_separate_z(current_spacing) or get_do_separate_z(new_spacing)):
            return resample(data, new_shape, current_spacing, new_spacing)
        if isinstance(data, torch.Tensor):
            data = data.cpu().numpy()
        if data.dtype not in (np.float16, np.float32) or not np.isfinite(data).all():
            return resample(data, new_shape, current_spacing, new_spacing)
        result = np.empty((data.shape[0], *new_shape), dtype=data.dtype)
        with ThreadPoolExecutor(max_workers=4) as pool:
            for channel, target in zip(data, result):
                _resize_channel(channel, target, order, pool)
        return result

    return resize


def _resize_channel(channel, target, order, pool):
    import numpy as np
    from scipy.ndimage import _nd_image, _ni_support, spline_filter

    zoom = np.asarray(channel.shape) / np.asarray(target.shape)
    low, high = float(channel.min()), float(channel.max())
    mode = _ni_support._extend_mode_to_code('nearest')
    padding = 0
    if order > 1:
        # Match scipy.ndimage.zoom's edge padding and global B-spline prefilter.
        padding = 12
        padded = np.pad(channel.astype(np.float64), padding, mode='edge')
        filtered = spline_filter(padded, order, output=np.float64, mode='nearest')
        del padded
    else:
        filtered = channel.astype(np.float64)

    # The Z ratio is one. Shifting each output slab by its native Z start
    # generates the same coordinates and applies the original C kernel.
    def slab(start):
        dest = target[start:start + 8]
        values = np.empty(dest.shape, dtype=np.float64)
        _nd_image.zoom_shift(filtered, zoom, np.array([start, 0., 0.]), values, order, mode, 0., padding, True)
        np.clip(values, low, high, out=values)
        dest[:] = values

    list(pool.map(slab, range(0, target.shape[0], 8)))
