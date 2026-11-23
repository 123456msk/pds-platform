"""Lossless storage-axis normalization; pixel positions and values are invariant.

Target voxel axes are LPI: i right->left, j anterior->posterior, k head->feet.
NIfTI affine values remain RAS millimetres, as required by the NIfTI format.
No deobliquing, registration, interpolation or intensity normalization occurs.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from uuid import uuid4

import nibabel as nib
import numpy as np
from nibabel.orientations import apply_orientation, axcodes2ornt, inv_ornt_aff, io_orientation, ornt_transform

CONTRACT_VERSION = 'canonical-lpi-mm-v3'
TARGET_AXCODES = ('L', 'P', 'I')
_UNIT_FACTORS = {'mm': 1., 'meter': 1000., 'micron': .001}


class StandardizationError(ValueError):
    pass


def sha256_file(path: Path, checkpoint=lambda: None) -> str:
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        while chunk := stream.read(8 * 1024 * 1024):
            checkpoint()
            digest.update(chunk)
    return digest.hexdigest()


def _geometry(image):
    shape = tuple(int(v) for v in image.shape)
    if len(shape) not in (3, 4) or any(value < 1 for value in shape):
        raise StandardizationError('Only nonempty 3D or 4D scalar NIfTI images are supported')
    if np.dtype(image.get_data_dtype()).kind not in 'biuf':
        raise StandardizationError('Only real scalar voxel values are supported')
    _, scode = image.header.get_sform(coded=True)
    _, qcode = image.header.get_qform(coded=True)
    if not int(scode) and not int(qcode):
        raise StandardizationError('Missing valid sform/qform; anatomical direction cannot be inferred')
    unit = image.header.get_xyzt_units()[0]
    if unit not in _UNIT_FACTORS:
        raise StandardizationError('Missing or unsupported spatial units; millimetres cannot be guessed')
    affine = np.asarray(image.header.get_sform() if int(scode) else image.header.get_qform(), dtype=np.float64).copy()
    affine[:3] *= _UNIT_FACTORS[unit]
    spacing = np.linalg.norm(affine[:3, :3], axis=0)
    if not np.isfinite(affine).all() or np.any(spacing <= 0) or abs(np.linalg.det(affine[:3, :3])) < 1e-12:
        raise StandardizationError('Nonfinite, singular or invalid spatial matrix')
    direction = affine[:3, :3] / spacing
    if not np.allclose(direction.T @ direction, np.eye(3), atol=1e-4, rtol=0):
        raise StandardizationError('Sheared grids require an explicit resampling workflow; no implicit interpolation is performed')
    return shape, affine, unit, int(scode), int(qcode)


def head_to_foot_order(shape, affine_mm, *, axis=None) -> dict:
    """Describe one-based slice order using patient-space Z, without voxels.

    RAS and LPS share the same superior-positive Z coordinate. Oblique slices
    retain their complete affine; their centres establish the head/foot order.
    A descriptor is constant-size even for very large/4D volumes.
    """
    shape = tuple(int(value) for value in shape[:3])
    affine = np.asarray(affine_mm, dtype=np.float64)
    if len(shape) != 3 or any(value < 1 for value in shape) or affine.shape != (4, 4) or not np.isfinite(affine).all():
        raise StandardizationError('Invalid geometry for patient Z slice ordering')
    if axis is None:
        orientation = io_orientation(affine)
        candidates = np.flatnonzero(orientation[:, 0] == 2)
        if len(candidates) != 1:
            raise StandardizationError('Cannot determine the superior/inferior voxel axis')
        axis = int(candidates[0])
    if axis not in (0, 1, 2):
        raise StandardizationError('Invalid superior/inferior voxel axis')
    delta = float(affine[2, axis])
    if abs(delta) <= max(1e-12, np.linalg.norm(affine[:3, axis]) * 1e-9):
        raise StandardizationError('Slice centres do not establish a monotonic patient Z order')
    count, reverse = shape[axis], delta > 0
    center = (np.asarray(shape, dtype=np.float64) - 1) / 2
    center[axis] = count - 1 if reverse else 0
    first = float((affine @ np.append(center, 1))[2])
    step = -abs(delta)
    return {'axis': axis, 'reverse': bool(reverse), 'count': count, 'index_base': 1,
        'coordinate': 'patient_z_mm', 'order': 'descending', 'reference': 'slice_center',
        'first_center_z_mm': first, 'last_center_z_mm': first + step * (count - 1),
        'step_z_mm': step}


def describe_transform(image) -> dict:
    """Header-only signed permutation with index transforms in both directions."""
    shape, affine, unit, scode, qcode = _geometry(image)
    orientation = ornt_transform(io_orientation(affine), axcodes2ornt(TARGET_AXCODES))
    standard_to_native = inv_ornt_aff(orientation, shape[:3])
    native_to_standard = np.linalg.inv(standard_to_native)
    standard_affine = affine @ standard_to_native
    axes = np.argsort(orientation[:, 0]).astype(int)
    standard_shape = [shape[axis] for axis in axes] + list(shape[3:])
    head_to_foot = head_to_foot_order(standard_shape, standard_affine, axis=2)
    if head_to_foot['reverse']:
        raise StandardizationError('Canonical slice axis must run from head to feet in patient Z')
    return {
        'contract_version': CONTRACT_VERSION, 'target_axcodes': list(TARGET_AXCODES),
        'original_axcodes': list(nib.aff2axcodes(affine)), 'original_shape': list(shape),
        'standard_shape': standard_shape, 'original_affine_ras_mm': affine.tolist(),
        'standard_affine_ras_mm': standard_affine.tolist(), 'original_units': unit,
        'standard_units': 'mm', 'selected_affine': 'sform' if scode else 'qform',
        'original_sform_code': scode, 'original_qform_code': qcode,
        'orientation_transform': orientation.tolist(),
        'standard_to_native_index': standard_to_native.tolist(),
        'native_to_standard_index': native_to_standard.tolist(),
        'voxel_values': 'scaled_values_preserved', 'interpolation': 'none',
        'obliquity_preserved': True, 'trailing_dimensions_preserved': True,
        'head_to_foot': head_to_foot,
    }


def canonicalize_image(image, *, checkpoint=lambda: None, values_checked=False):
    """Return (NIfTI, transform). The returned data is a permutation/flip view.

    Scaling from the source header is applied once by nibabel's ArrayProxy;
    the output stores those actual values with unit slope/intercept.
    """
    transform = describe_transform(image)
    checkpoint()
    values = np.asanyarray(image.dataobj)
    if not values_checked and values.dtype.kind == 'f':
        # Check one source slab at a time to avoid a second full-size boolean array.
        for index in range(values.shape[0]):
            checkpoint()
            if not np.isfinite(values[index]).all():
                raise StandardizationError('Image contains nonfinite voxel values')
    values = apply_orientation(values, np.asarray(transform['orientation_transform']))
    header = image.header.copy()
    header.set_data_dtype(values.dtype)
    header.set_slope_inter(1., 0.)
    # Keep temporal spacing/units and other image metadata. Clear obsolete
    # slice-timing / dim_info axes, whose meaning changes when axes are permuted.
    header.set_dim_info()
    for field in ('slice_start', 'slice_end', 'slice_code', 'slice_duration'):
        header[field] = 0
    klass = nib.Nifti2Image if isinstance(image, nib.Nifti2Image) or any(v > 32767 for v in values.shape) else nib.Nifti1Image
    if klass is nib.Nifti1Image and not isinstance(header, nib.Nifti1Header):
        header = nib.Nifti1Header.from_header(header)
    affine = np.asarray(transform['standard_affine_ras_mm'])
    result = klass(values, affine, header=header)
    code = transform['original_sform_code'] or transform['original_qform_code']
    result.set_sform(affine, code=code)
    result.set_qform(affine, code=code, strip_shears=False)
    result.header.set_xyzt_units('mm', image.header.get_xyzt_units()[1])
    result.header.set_data_dtype(values.dtype)
    result.header.set_slope_inter(1., 0.)
    if tuple(nib.aff2axcodes(result.affine)) != TARGET_AXCODES:
        raise StandardizationError('Failed to establish the requested LPI axes')
    transform['head_to_foot'] = head_to_foot_order(result.shape, result.affine, axis=2)
    if transform['head_to_foot']['reverse']:
        raise StandardizationError('Output slice axis does not descend along patient Z')
    return result, transform


def _atomic_image(image, destination: Path, *, overwrite=False, checkpoint=lambda: None):
    destination = Path(destination).resolve()
    if not destination.name.lower().endswith(('.nii', '.nii.gz')):
        raise StandardizationError('Destination must end in .nii or .nii.gz')
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists() and not overwrite:
        raise FileExistsError(destination)
    suffix = '.nii.gz' if destination.name.lower().endswith('.nii.gz') else '.nii'
    temporary = destination.with_name(f'.{uuid4().hex}.pending{suffix}')
    try:
        checkpoint()
        nib.save(image, temporary)
        checkpoint()
        with temporary.open('r+b') as stream:
            os.fsync(stream.fileno())
        if overwrite:
            os.replace(temporary, destination)
        else:
            # A concurrent batch must not overwrite an output created meanwhile.
            os.link(temporary, destination)
            temporary.unlink()
    finally:
        temporary.unlink(missing_ok=True)


def standardize_nifti(source, destination, *, overwrite=False, provenance=None, checkpoint=lambda: None) -> dict:
    """Write one canonical file atomically. Never permits an in-place rewrite.

    Source and destination hashes support idempotent batch manifests; metadata
    is returned to the caller instead of silently writing a second sidecar.
    """
    source, destination = Path(source).resolve(), Path(destination).resolve()
    if source == destination or (destination.exists() and os.path.samefile(source, destination)):
        raise StandardizationError('Source and destination must be different files; originals are immutable')
    before = source.stat()
    source_hash = sha256_file(source, checkpoint)
    image = nib.load(source)
    result, transform = canonicalize_image(image, checkpoint=checkpoint)
    if source.stat().st_size != before.st_size or source.stat().st_mtime_ns != before.st_mtime_ns:
        raise StandardizationError('Source changed during conversion')
    _atomic_image(result, destination, overwrite=overwrite, checkpoint=checkpoint)
    metadata = {**transform, 'source_sha256': source_hash, 'output_sha256': sha256_file(destination, checkpoint),
        'source_name': source.name, 'output_name': destination.name}
    if provenance:
        metadata['provenance'] = provenance
    return metadata


def transform_range(selected: dict, transform: dict) -> dict:
    """Map a native closed integer slice interval to the canonical grid."""
    axis, start, end = int(selected.get('axis', 2)), int(selected['start']), int(selected['end'])
    shape = transform['original_shape']
    if axis not in (0, 1, 2) or not 0 <= start <= end < shape[axis]:
        raise StandardizationError('Slice range is outside the source grid')
    matrix = np.asarray(transform['native_to_standard_index'])
    output_axis = int(np.argmax(np.abs(matrix[:3, axis])))
    values = [matrix[output_axis, axis] * value + matrix[output_axis, 3] for value in (start, end)]
    return {'axis': output_axis, 'start': int(round(min(values))), 'end': int(round(max(values)))}


def verify_same_grid(left, right, *, tolerance_mm=1e-4):
    """Check dimensions and physical matrices in mm, including source units."""
    ls, la, *_ = _geometry(left)
    rs, ra, *_ = _geometry(right)
    if ls[:3] != rs[:3] or not np.allclose(la, ra, atol=tolerance_mm, rtol=0):
        raise StandardizationError('Image and mask do not share the same spatial grid')
    return True
