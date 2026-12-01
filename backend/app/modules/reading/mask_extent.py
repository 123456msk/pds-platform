"""Reading overlays in native axial slice order, independent of analysis localization."""

from functools import lru_cache
from pathlib import Path

import nibabel as nib
import numpy as np

from app.modules.imaging.spatial import describe_image, validate_range


def mask_layer_counts(image_geometry, mask_path):
    axis = image_geometry['head_to_foot']['axis']
    stat = mask_path.stat()
    version = (stat.st_size, stat.st_mtime_ns)
    counts = _mask_layer_counts(
        mask_path, version, axis,
        tuple(image_geometry['shape']), tuple(map(tuple, image_geometry['affine_lps'])),
    )
    current = mask_path.stat()
    if (current.st_size, current.st_mtime_ns) != version:
        raise OSError('前列腺掩膜版本已变化')
    return counts


@lru_cache(maxsize=128)
def _mask_layer_counts(path: Path, version: tuple[int, int], axis: int, shape: tuple, affine_lps: tuple):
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
    occupied = np.zeros(shape[axis], dtype=np.int64)
    reduced_axes = tuple(other for other in range(3) if other != axis)
    for start in range(0, shape[2], slab_depth):
        end = min(start + slab_depth, shape[2])
        slab = (slice(None), slice(None), slice(start, end))
        if mask.ndim == 4:
            slab = (*slab, 0)
        layers = np.count_nonzero(proxy[slab] > 0, axis=reduced_axes)
        if axis == 2:
            occupied[start:end] = layers
        else:
            occupied += layers

    occupied.setflags(write=False)
    return occupied


def source_layer_counts(geometry, paths):
    axis = geometry['head_to_foot']['axis']
    counts = np.zeros(geometry['shape'][axis], dtype=np.int64)
    for path in paths.values():
        counts += mask_layer_counts(geometry, path)
    return counts


def display_layer_counts(result, source, geometry, image_path, mask_paths, raw=None):
    """Clip initial segmentation noise to its trusted WG span. Later manual counts
    belong to one immutable set of masks, so remapping/changed grids cannot reuse them."""
    axis = geometry['head_to_foot']['axis']
    stored = (source.get('metadata') or {}).get('display_coverage') or {}
    if stored.get('masks') == source['masks'] and stored.get('grid_id') == geometry['grid_id']:
        counts = stored.get('occupied_counts')
        if isinstance(counts, list) and len(counts) == geometry['shape'][axis]:
            return np.asarray(counts, dtype=np.int64)
    counts = source_layer_counts(geometry, mask_paths) if raw is None else raw.copy()
    kind = source['kind']
    if result.get('phase') == 'segmentation' and kind in {'t2w', 'ct'}:
        from app.modules.analysis.prostate_location import saved_mri_localization, uses_legacy_mri_location

        position = result.get('ct_localization' if kind == 'ct' else 'mri_localization') or {}
        if kind == 't2w' and uses_legacy_mri_location(position):
            position = saved_mri_localization(image_path, mask_paths['wg'], source['series_id']) or {}
        if (position.get('series_id') == source['series_id'] and position.get('grid_id') == geometry['grid_id']
                and position.get('axial_range')):
            span = validate_range(position['axial_range'], geometry)
            counts[:span['start']] = 0
            counts[span['end'] + 1:] = 0
    return counts


def range_response(geometry, counts):
    layers = np.flatnonzero(counts)
    return {'axis': geometry['head_to_foot']['axis'], 'count': len(counts),
            'range': {'start': int(layers[0]), 'end': int(layers[-1])} if layers.size else None,
            'occupied_counts': counts.tolist()}


def prostate_slice_range(image_geometry: dict, mask_path: Path) -> dict | None:
    if not image_geometry['spatial_verified']:
        return None
    return range_response(image_geometry, mask_layer_counts(image_geometry, mask_path))
