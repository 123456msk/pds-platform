"""Summarize the occupied native axial layers of a saved WG mask."""

from functools import lru_cache
from pathlib import Path

import nibabel as nib
import numpy as np

from app.modules.imaging.spatial import describe_image


def prostate_slice_range(image_geometry: dict, mask_path: Path) -> dict | None:
    if not image_geometry['spatial_verified']:
        return None
    order = image_geometry['head_to_foot']
    stat = mask_path.stat()
    version = (stat.st_size, stat.st_mtime_ns)
    extent = _mask_extent(
        mask_path, version, order['axis'],
        tuple(image_geometry['shape']), tuple(map(tuple, image_geometry['affine_lps'])),
    )
    current = mask_path.stat()
    if (current.st_size, current.st_mtime_ns) != version:
        raise OSError('前列腺掩膜版本已变化')
    return {
        'axis': order['axis'], 'count': order['count'],
        'range': {'start': extent[0], 'end': extent[1]} if extent else None,
    }


@lru_cache(maxsize=128)
def _mask_extent(path: Path, version: tuple[int, int], axis: int, shape: tuple, affine_lps: tuple):
    mask = nib.load(path, mmap='r', keep_file_open=True)
    if tuple(mask.shape) not in (shape, (*shape, 1)):
        raise ValueError('前列腺掩膜尺寸与影像不一致')
    geometry = describe_image(mask)
    if not geometry['spatial_verified'] or not np.allclose(geometry['affine_lps'], affine_lps, atol=1e-4, rtol=0):
        raise ValueError('前列腺掩膜空间坐标与影像不一致')

    # NIfTI stores Z slabs contiguously. Read in that order, including for
    # historical images whose axial slice axis is a different native axis.
    proxy = mask.dataobj
    slab_depth = max(1, 8 * 1024**2 // (shape[0] * shape[1] * max(proxy.dtype.itemsize, 8)))
    occupied = np.zeros(shape[axis], dtype=bool)
    reduced_axes = tuple(other for other in range(3) if other != axis)
    for start in range(0, shape[2], slab_depth):
        end = min(start + slab_depth, shape[2])
        slab = (slice(None), slice(None), slice(start, end))
        if mask.ndim == 4:
            slab = (*slab, 0)
        layers = np.any(proxy[slab] > 0, axis=reduced_axes)
        if axis == 2:
            occupied[start:end] = layers
        else:
            occupied |= layers

    layers = np.flatnonzero(occupied)
    return (int(layers[0]), int(layers[-1])) if layers.size else None
