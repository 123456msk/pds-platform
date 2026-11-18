"""Header-only mapping from displayed voxel planes to original DICOM numbers.

InstanceNumber is an acquisition label, not an array index or a file name.
Mappings are exposed only for a verified source lattice, including lossless
axis changes and exact crops. Arbitrary resampled grids have no invented IDs.
"""
from functools import lru_cache
from itertools import product
from pathlib import Path
import math
import zipfile

import numpy as np
import pydicom


def _instance(value):
    try:
        number = float(value)
        return int(number) if math.isfinite(number) and number.is_integer() else None
    except (TypeError, ValueError, OverflowError):
        return None


@lru_cache(maxsize=64)
def _archive_records(path: str, size: int, modified: int):
    from app.modules.imaging.standardizer.dicom import read_frames
    records = []
    with zipfile.ZipFile(path) as archive:
        for member in archive.infolist():
            if member.is_dir() or not member.filename.lower().endswith(('.dcm', '.ima')):
                continue
            with archive.open(member) as handle:
                dataset = pydicom.dcmread(handle, stop_before_pixels=True)
            records.extend(frame.header for frame in read_frames(Path(member.filename), dataset))
    return tuple(records)


def _records(metadata: dict, archive: Path | None):
    records = metadata.get('source_slices') or []
    # Early sidecars omitted InstanceNumber, lattice, or grouping fields. The
    # preserved archive is authoritative; its header-only result is cached.
    fields = {'instance_number', 'position_lps', 'orientation_lps', 'pixel_spacing', 'rows', 'columns'}
    needed = not records or any(not fields <= row.keys() for row in records)
    if len(metadata.get('volumes') or []) > 1:
        needed |= any('b_value_s_per_mm2' not in row for row in records)
    if needed and archive and archive.is_file():
        stat = archive.stat()
        return _archive_records(str(archive.resolve()), stat.st_size, stat.st_mtime_ns)
    return records


def _equal(left, right):
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return bool(np.isclose(left, right, atol=1e-4, rtol=0))
    if isinstance(left, (tuple, list)) and isinstance(right, (tuple, list)):
        return len(left) == len(right) and all(_equal(a, b) for a, b in zip(left, right))
    return str(left) == str(right)


def _volume_records(records, spec, count):
    selected = list(records)
    for key, source_key in [('b_value_s_per_mm2', 'b_value_s_per_mm2'),
                            ('temporal_position', 'temporal_position'),
                            ('acquisition_number', 'acquisition_number'),
                            ('echo_number', 'echo_number'), ('image_type', 'image_type')]:
        value = spec.get(key)
        if value is not None and value != '' and value != []:
            selected = [row for row in selected if _equal(row.get(source_key), value)]
    gradient = spec.get('gradient_orientation_lps', spec.get('gradient_orientation_raw'))
    if gradient:
        selected = [row for row in selected if _equal(row.get('gradient_orientation_lps'), gradient)]
    if count > 1 and not spec:
        return []
    return selected


def _source_lattice(records):
    first = records[0]
    orientation = np.asarray(first['orientation_lps'], dtype=float).reshape(2, 3)
    if not np.allclose(orientation @ orientation.T, np.eye(2), atol=1e-4, rtol=0):
        return None
    normal = np.cross(*orientation)
    positions = np.asarray([row['position_lps'] for row in records], dtype=float)
    if positions.shape != (len(records), 3) or not np.isfinite(positions).all():
        return None
    for row in records:
        if not np.allclose(row['orientation_lps'], orientation.ravel(), atol=1e-5, rtol=0):
            return None
    projections = positions @ normal
    order = np.argsort(projections)
    projections = projections[order]
    if len(projections) < 2 or np.any(np.diff(projections) < 1e-4):
        return None  # Single-plane/ambiguous repeated acquisitions have no inferred spacing.
    step = float((projections[-1] - projections[0]) / (len(projections) - 1))
    expected = projections[0] + step * np.arange(len(projections))
    if not np.allclose(projections, expected, atol=.02, rtol=0):
        return None
    expected_positions = positions[order[0]] + np.outer(step * np.arange(len(records)), normal)
    if not np.allclose(positions[order], expected_positions, atol=.02, rtol=0):
        return None
    spacing = first.get('pixel_spacing')
    if not spacing or len(spacing) != 2 or not all(float(v) > 0 for v in spacing):
        return None
    if any((int(row['columns']), int(row['rows'])) != (int(first['columns']), int(first['rows']))
           or not np.allclose(row['pixel_spacing'], spacing, atol=1e-5, rtol=0) for row in records):
        return None
    affine = np.eye(4)
    affine[:3, 0] = orientation[0] * spacing[1]
    affine[:3, 1] = orientation[1] * spacing[0]
    affine[:3, 2] = normal * step
    affine[:3, 3] = positions[order[0]]
    shape = (int(first['columns']), int(first['rows']), len(records))
    return normal, projections, order, affine, shape


def _exact_crop(current, shape, original, original_shape):
    mapping = np.linalg.solve(original, current)
    signed = np.rint(mapping[:3, :3])
    if not (np.allclose(mapping[:3, :3], signed, atol=1e-5, rtol=0)
            and np.all(np.sum(np.abs(signed), axis=0) == 1)
            and np.all(np.sum(np.abs(signed), axis=1) == 1)):
        return False
    offset = np.rint(mapping[:3, 3])
    if not np.allclose(mapping[:3, 3], offset, atol=1e-3, rtol=0):
        return False
    for corner in product(*[(0, int(n) - 1) for n in shape]):
        index = signed @ corner + offset
        if np.any(index < 0) or np.any(index >= original_shape):
            return False
    return True


def slice_provenance(image: dict, metadata: dict, archive: Path | None = None) -> dict | None:
    """Return per-volume original instance labels indexed by the current axis.

    No pixels, database writes, or source-file changes. Missing/ambiguous source
    information simply suppresses DICOM labels while physical navigation works.
    """
    if metadata.get('source_format') != 'dicom' and not archive:
        return None
    try:
        rows = _records(metadata, archive)
        shape = image['shape'][:3]
        affine = np.asarray(image['geometry']['affine_lps'], dtype=float)
        if affine.shape != (4, 4) or not np.isfinite(affine).all():
            return None
        count = image['shape'][3] if len(image['shape']) == 4 else 1
        specs = metadata.get('volumes') or []
        if count > 1 and len(specs) != count:
            return None
        result, selected_axis = [], None
        for vi in range(count):
            records = _volume_records(rows, specs[vi] if len(specs) == count else {}, count)
            if not records:
                return None
            lattice = _source_lattice(records)
            if lattice is None:
                return None
            normal, projections, order, original, original_shape = lattice
            if not _exact_crop(affine, shape, original, original_shape):
                return None
            coefficients = normal @ affine[:3, :3]
            axis = int(np.argmax(np.abs(coefficients)))
            if selected_axis is not None and selected_axis != axis:
                return None
            selected_axis = axis
            if np.any(np.abs(np.delete(coefficients, axis)) > 1e-4):
                return None
            requested = normal @ affine[:3, 3] + coefficients[axis] * np.arange(shape[axis])
            right = np.clip(np.searchsorted(projections, requested), 0, len(projections) - 1)
            left = np.maximum(0, right - 1)
            nearest = np.where(np.abs(projections[right] - requested) < np.abs(projections[left] - requested), right, left)
            matches = np.abs(projections[nearest] - requested) <= .02
            numbers = [_instance(records[int(order[index])].get('instance_number')) if valid else None
                       for index, valid in zip(nearest, matches)]
            if not any(value is not None for value in numbers):
                return None
            volume = {'instance_numbers': numbers}
            if any(int(row.get('frame_count', 1)) > 1 for row in records):
                volume['frame_numbers'] = [int(records[int(order[index])]['frame_index']) + 1 if valid else None
                                          for index, valid in zip(nearest, matches)]
            result.append(volume)
        return {'axis': selected_axis, 'volumes': result, 'source': 'dicom_instance_number',
                'tag': '0020,0013'}
    except (KeyError, TypeError, ValueError, OSError, ArithmeticError, np.linalg.LinAlgError, zipfile.BadZipFile):
        return None
