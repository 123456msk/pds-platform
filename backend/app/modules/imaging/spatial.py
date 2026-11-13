"""One spatial contract for import, viewing, ROI selection and model adapters.

New derived inputs use LPI voxel order: right->left, front->back, head->feet.
Original files remain immutable. Historical/local grids can still be described.
NIfTI affines remain RAS; API physical coordinates are LPS millimetres.
"""
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
import json

import nibabel as nib
import numpy as np
from pds_image_standardizer import head_to_foot_order

CONTRACT_VERSION = 'canonical-lpi-mm-v3'
RAS_TO_LPS = np.diag([-1., -1., 1., 1.])


def describe_image(image, reference_id: str = '') -> dict:
    affine = np.array(image.affine, dtype=float, copy=True)
    unit = image.header.get_xyzt_units()[0]
    factor = {'meter': 1000., 'mm': 1., 'micron': .001}.get(unit, 1.)
    affine[:3, :] *= factor
    affine = RAS_TO_LPS @ affine
    spacing = np.linalg.norm(affine[:3, :3], axis=0)
    shape = list(image.shape[:3])
    if len(shape) != 3 or not np.isfinite(affine).all() or np.any(spacing <= 0) or abs(np.linalg.det(affine[:3, :3])) < 1e-12:
        raise ValueError('影像空间矩阵或尺寸无效')
    direction = affine[:3, :3] / spacing
    _, scode = image.header.get_sform(coded=True)
    _, qcode = image.header.get_qform(coded=True)
    orthogonal = bool(np.allclose(direction.T @ direction, np.eye(3), atol=1e-4, rtol=0))
    issues = []
    if not int(scode) and not int(qcode):
        issues.append('缺少有效 sform/qform，不能确定解剖方向')
    if unit == 'unknown':
        issues.append('未声明空间长度单位，请导出带毫米单位的 NIfTI')
    if not orthogonal:
        issues.append('影像含剪切网格，需要先按真实空间重采样')
    orientation = nib.orientations.io_orientation(affine)
    assignment = tuple(int(np.flatnonzero(orientation[:, 0] == axis)[0]) for axis in range(3))
    axes = {}
    for name, world_axis, wanted_sign in [('axial', 2, -1), ('coronal', 1, 1), ('sagittal', 0, 1)]:
        axis = assignment[world_axis]
        axes[name] = {'axis': axis, 'reverse': bool(direction[world_axis, axis] * wanted_sign < 0), 'count': shape[axis]}
    head_to_foot = head_to_foot_order(shape, affine, axis=axes['axial']['axis'])
    signature = json.dumps({'shape': shape, 'affine_lps': np.round(affine, 7).tolist()}, separators=(',', ':'))
    canonical = not issues and unit == 'mm' and tuple(nib.aff2axcodes(image.affine)) == ('L', 'P', 'I')
    return {'contract_version': CONTRACT_VERSION if canonical else 'native-lps-mm-v2',
            'canonical_orientation': 'LPI' if canonical else None,
            'grid_id': sha256(signature.encode()).hexdigest()[:32],
            'shape': shape, 'affine_lps': affine.tolist(), 'spacing_mm': spacing.tolist(),
            'origin_lps': affine[:3, 3].tolist(), 'direction_lps': direction.ravel().tolist(),
            'anatomical_axes': axes, 'head_to_foot': head_to_foot, 'spatial_verified': not issues, 'issues': issues,
            'reference_id': reference_id, 'source_units': unit,
            'selected_affine': 'sform' if int(scode) else 'qform' if int(qcode) else 'unspecified',
            'sform_code': int(scode), 'qform_code': int(qcode)}


@lru_cache(maxsize=256)
def _describe(path: str, size: int, modified: int):
    return describe_image(nib.load(path))


def describe_path(path: Path, reference_id: str = '') -> dict:
    stat = path.stat()
    value = dict(_describe(str(path.resolve()), stat.st_size, stat.st_mtime_ns))
    value['reference_id'] = reference_id
    return value


def validate_range(selected: dict, geometry: dict, *, require_grid=True) -> dict:
    if not geometry['spatial_verified']:
        raise ValueError('；'.join(geometry['issues']))
    grid_id = selected.get('grid_id', '')
    if (require_grid and not grid_id) or (grid_id and grid_id != geometry['grid_id']):
        raise ValueError('影像网格已变化或范围缺少空间标识，请重新看图选择范围')
    axis = selected.get('axis', 2)
    affine = np.asarray(geometry['affine_lps'])
    # Recompute from the matrix at this boundary; stale/display labels never
    # override the physical grid actually submitted to the model.
    order = head_to_foot_order(geometry['shape'], affine)
    if axis != order['axis']:
        raise ValueError('所选范围不是该影像的轴向切片，请重新看图选择')
    start, end = selected['start'], selected['end']
    if not 0 <= start <= end < geometry['shape'][axis]:
        raise ValueError('范围超出当前影像切片数量')
    normal = affine[:3, axis] / np.linalg.norm(affine[:3, axis])
    center = (np.array(geometry['shape'], dtype=float) - 1) / 2
    planes = []
    for position in [start - .5, end + .5]:
        index = center.copy(); index[axis] = position
        planes.append((affine @ np.append(index, 1))[:3].tolist())
    first, last = ((order['count'] - end, order['count'] - start) if order['reverse'] else (start + 1, end + 1))
    display = {'start': first, 'end': last, 'index_base': 1, 'order': 'head_to_foot',
        'first_center_z_mm': order['first_center_z_mm'] + (first - 1) * order['step_z_mm'],
        'last_center_z_mm': order['first_center_z_mm'] + (last - 1) * order['step_z_mm']}
    return {**selected, 'axis': axis, 'grid_id': geometry['grid_id'],
            'contract_version': CONTRACT_VERSION, 'end_inclusive': True,
            'boundary_centers_lps_mm': planes, 'normal_lps': normal.tolist(),
            'head_to_foot_range': display,
            'boundary_z_mm': sorted([point[2] for point in planes], reverse=True)}


def native_crop(image, selected: tuple[int, int], axis: int = 2):
    import SimpleITK as sitk
    first, last = selected
    if axis not in (0, 1, 2) or not 0 <= first <= last < image.GetSize()[axis]:
        raise ValueError('范围超出影像原始网格')
    size = list(image.GetSize()); size[axis] = last - first + 1
    index = [0, 0, 0]; index[axis] = first
    return sitk.RegionOfInterest(image, size, index)


def read_spatial_image(path: Path, volume=0):
    """Read the same affine and intensity scaling used by the browser, not an ITK alternate qform."""
    import SimpleITK as sitk
    image = nib.load(str(path))
    geometry = describe_image(image)
    if not geometry['spatial_verified']:
        raise ValueError('；'.join(geometry['issues']))
    if image.ndim == 4:
        if not 0 <= volume < image.shape[3]:
            raise ValueError('第四维影像组超出范围')
        data = np.asanyarray(image.dataobj[..., volume])
    elif image.ndim == 3:
        data = np.asanyarray(image.dataobj)
    else:
        raise ValueError('分析需要 3D 影像或已选择空间体积的 4D 影像')
    result = sitk.GetImageFromArray(np.ascontiguousarray(data.transpose(2, 1, 0)))
    result.SetOrigin(geometry['origin_lps']); result.SetSpacing(geometry['spacing_mm'])
    result.SetDirection(geometry['direction_lps'])
    return result
