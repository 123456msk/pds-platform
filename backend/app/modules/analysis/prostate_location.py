"""Derive positioning from the largest connected region of a WG mask."""
from functools import lru_cache
from pathlib import Path

import nibabel as nib
import numpy as np

from app.modules.imaging.spatial import describe_path, validate_range

from .artifacts import file_version
from .contracts import AnalysisError


LARGEST_COMPONENT_METHOD = 'largest_connected_component'


def locate_prostate(labels: np.ndarray, geometry: dict, series_id: int, kind: str) -> dict | None:
    """Use XYZ voxel indices on this modality's own physical grid."""
    projections = [labels.sum(axis=tuple(other for other in range(3) if other != axis), dtype=np.int64)
                   for axis in range(3)]
    foreground = int(projections[0].sum())
    if not foreground:
        return None

    axis = geometry['anatomical_axes']['axial']['axis']
    occupied = [np.flatnonzero(projection) for projection in projections]
    bounds = [(int(indices[0]), int(indices[-1])) for indices in occupied]
    start, end, center, metadata = _largest_component(labels, bounds, axis)
    metadata['foreground_voxels'] = foreground

    axial_range = {'start': start, 'end': end, 'axis': axis, 'grid_id': geometry['grid_id']}
    display_range = validate_range(axial_range, geometry)['head_to_foot_range']
    return {'series_id': series_id, 'kind': kind, 'grid_id': geometry['grid_id'],
            'start_head_to_foot': display_range['start'], 'head_to_foot_range': display_range,
            'axial_range': {**axial_range, 'index_base': 0, 'end_inclusive': True},
            'centroid_lps_mm': (np.asarray(geometry['affine_lps']) @ [*center, 1.])[:3].tolist(),
            'metadata': metadata}


def _largest_component(labels, bounds, axis):
    import SimpleITK as sitk

    roi = tuple(slice(start, end + 1) for start, end in bounds)
    cropped_zyx = np.ascontiguousarray(labels[roi].transpose(2, 1, 0), dtype=np.uint8)
    components = sitk.ConnectedComponent(sitk.GetImageFromArray(cropped_zyx), False)
    stats = sitk.LabelShapeStatisticsImageFilter()
    stats.SetComputePerimeter(False)
    stats.Execute(components)
    largest = max(stats.GetLabels(), key=stats.GetNumberOfPixels)
    box = stats.GetBoundingBox(largest)
    start = bounds[axis][0] + box[axis]
    center = [origin + offset for (origin, _), offset in zip(bounds, stats.GetCentroid(largest))]
    return start, start + box[axis + 3] - 1, center, {
        'localization_method': LARGEST_COMPONENT_METHOD, 'connectivity': 6,
        'component_count': stats.GetNumberOfLabels(), 'component_voxels': stats.GetNumberOfPixels(largest)}


def uses_legacy_mri_location(location: dict | None) -> bool:
    return ((location or {}).get('metadata') or {}).get('localization_method') == 'whole_gland'


def saved_mri_localization(image_path: Path, mask_path: Path, series_id: int) -> dict | None:
    """Read a previous MRI result without writing to its stored files or metadata."""
    return _saved_mri_localization(image_path, mask_path, file_version(image_path), file_version(mask_path), series_id)


@lru_cache(maxsize=64)
def _saved_mri_localization(image_path, mask_path, image_version, mask_version, series_id):
    geometry = describe_path(image_path)
    mask_geometry = describe_path(mask_path)
    if (not geometry['spatial_verified'] or not mask_geometry['spatial_verified']
            or mask_geometry['shape'] != geometry['shape']
            or not np.allclose(mask_geometry['affine_lps'], geometry['affine_lps'], atol=1e-4, rtol=0)):
        raise AnalysisError('MRI 掩膜与影像空间不一致，请重新核对分割结果')
    mask = np.asanyarray(nib.load(mask_path).dataobj)
    if mask.ndim != 3 or not np.logical_or(mask == 0, mask == 1).all():
        raise AnalysisError('MRI 全腺定位需要三维二值掩膜')
    location = locate_prostate(mask, geometry, series_id, 't2w')
    if file_version(image_path) != image_version or file_version(mask_path) != mask_version:
        raise AnalysisError('MRI 影像或掩膜已更新，请重新打开结果')
    return location
