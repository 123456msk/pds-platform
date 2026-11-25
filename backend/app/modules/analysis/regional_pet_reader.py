"""MRI and PET planes from verified original PSMA inputs."""
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from threading import RLock

from fastapi import HTTPException
import nibabel as nib
import numpy as np

from app.modules.imaging.spatial import describe_image
from app.modules.reading.streaming import raw_path, reading_volume, version
from .algorithms.alignment.transforms import affine_transform
from .artifacts import cached_sha256, file_version
from .contracts import AnalysisError


MAX_CACHE_ENTRIES = 8
IMAGE_ERRORS = (HTTPException, nib.filebasedimages.ImageFileError, OSError, RuntimeError, TypeError, ValueError)


@contextmanager
def _open_verified_volume(path, revision):
    with reading_volume(revision):
        raw = raw_path(path, revision)
        yield nib.load(str(raw), mmap=True)
    if version(path) != revision:
        raise ValueError('Native image changed while reading its pixels')


@dataclass(slots=True)
class NativeVolume:
    path: Path
    revision: str
    shape: tuple[int, int, int]
    affine: np.ndarray | None
    spacing: list[float]
    anatomical_axes: dict | None

    def plane(self, index):
        with _open_verified_volume(self.path, self.revision) as image:
            loc = (slice(None), slice(None), index)
            if image.ndim == 4:
                loc = (*loc, 0)
            return np.asarray(image.dataobj[loc], dtype='<f8').T.tobytes()


@dataclass(slots=True)
class RegionalVolume:
    metadata: dict
    mri: nib.Nifti1Image
    mask: nib.Nifti1Image
    mapped: nib.Nifti1Image
    mapped_support: nib.Nifti1Image
    mask_slices: frozenset[int]
    native_mri: NativeVolume | None
    native_pet: NativeVolume | None
    overlay_offset: tuple[int, int, int] | None

    files: dict | None = None

    def mri_plane(self, index):
        width, height, depth = self.native_mri.shape if self.native_mri else self.mri.shape
        if not 0 <= index < depth:
            return None
        pixels = self.native_mri.plane(index) if self.native_mri else (
            np.asarray(self.mri.dataobj[:, :, index], dtype='<f8').T.tobytes())
        if self.overlay_offset is None:
            return pixels + bytes(width * height * 10)
        x_origin, y_origin, z_origin = self.overlay_offset
        overlay_index = index - z_origin
        if overlay_index not in self.mask_slices:
            return pixels + bytes(width * height * 10)
        mask = np.asarray(self.mask.dataobj[:, :, overlay_index]).T > 0
        pet = np.asarray(self.mapped.dataobj[:, :, overlay_index], dtype='<f8').T
        support = mask & (np.asarray(self.mapped_support.dataobj[:, :, overlay_index]).T > 0) & np.isfinite(pet)
        pet = np.where(support, pet, 0).astype('<f8', copy=False)
        if mask.shape != (height, width):
            crop_height, crop_width = mask.shape
            padding = ((y_origin, height - crop_height - y_origin), (x_origin, width - crop_width - x_origin))
            mask, pet, support = (np.pad(plane, padding) for plane in (mask, pet, support))
        return b''.join((pixels, pet.tobytes(), mask.tobytes(), support.tobytes()))

    def pet_full_range(self):
        source = self.native_pet
        if source is None:
            return None
        key = (source.path, source.revision)
        with _range_locks[hash(key) % len(_range_locks)]:
            return list(_native_pet_range(*key))

    def pet_plane(self, index, contour=False):
        if self.native_pet is None or not 0 <= index < self.native_pet.shape[2]:
            return None
        pixels = self.native_pet.plane(index)
        info = self.metadata['native_pet']
        if not contour or 'mask_offset' not in info:
            return pixels
        width, height, _ = self.native_pet.shape
        mask = np.zeros((height, width), dtype=np.uint8)
        x, y, z = info['mask_offset']
        sx, sy, sz = info['mask_shape']
        if 0 <= index - z < sz:
            saved = nib.load(str(self.files['pet-mask']), mmap=True)
            mask[y:y+sy, x:x+sx] = np.asarray(saved.dataobj[:, :, index-z]).T > 0
        return pixels + mask.tobytes()


_cache: OrderedDict[tuple, RegionalVolume] = OrderedDict()
_cache_lock = RLock()
_load_locks = [RLock() for _ in range(16)]
_range_locks = [RLock() for _ in range(16)]


def _range(minimum, maximum):
    if minimum < maximum:
        return [float(minimum), float(maximum)]
    if maximum > 0:
        return [0., float(maximum)]
    if minimum < 0:
        return [float(minimum), 0.]
    return [0., 1.]


def _native_volume(path, digest):
    if path is None or not digest:
        return None
    try:
        revision = version(path)
        if cached_sha256(path) != digest:
            return None
        image = nib.load(str(path), mmap=True)
        if image.ndim != 3 and (image.ndim != 4 or image.shape[3] != 1):
            return None
        geometry = describe_image(image)
        if version(path) != revision:
            return None
        verified = geometry['spatial_verified']
        affine = np.asarray(geometry['affine_lps']) if verified else None
        axes = geometry['anatomical_axes'] if verified else None
        return NativeVolume(path, revision, tuple(image.shape[:3]), affine, geometry['spacing_mm'], axes)
    except IMAGE_ERRORS:
        return None


def _native_pet_info(source, matrix, mri_affine, mri_shape, mri_slice):
    link = None
    if matrix is not None and mri_affine is not None and source.affine is not None:
        try:
            affine_transform(matrix)
            link = np.linalg.solve(source.affine, np.asarray(matrix) @ mri_affine)
        except (AnalysisError, TypeError, ValueError):
            pass
    width, height, depth = source.shape
    default_slice = depth // 2
    if link is not None:
        mri_center = [(mri_shape[0] - 1) / 2, (mri_shape[1] - 1) / 2, mri_slice, 1]
        default_slice = int(np.clip(round(float(link[2] @ mri_center)), 0, depth - 1))

    return {
        'width': width, 'height': height, 'spacing': source.spacing[:2],
        'slices': list(range(depth)), 'default_slice': default_slice,
        'affine_lps': source.affine.tolist() if source.affine is not None else None,
        'anatomical_axes': source.anatomical_axes,
        'mri_to_pet_index': link.tolist() if link is not None else None, 'content_revision': source.revision,
    }


@lru_cache(maxsize=MAX_CACHE_ENTRIES * 2)
def _native_pet_range(path, revision):
    """Scan only when exact full-volume PET extrema are needed."""
    low, high = np.inf, -np.inf
    with _open_verified_volume(path, revision) as image:
        depth = image.shape[2]
        for first in range(0, depth, 16):
            loc = (slice(None), slice(None), slice(first, first + 16))
            if image.ndim == 4:
                loc = (*loc, 0)
            pixels = np.asarray(image.dataobj[loc])
            if pixels.dtype.kind == 'f':
                finite = np.isfinite(pixels)
                low = min(low, np.min(pixels, where=finite, initial=np.inf))
                high = max(high, np.max(pixels, where=finite, initial=-np.inf))
            else:
                low, high = min(low, pixels.min()), max(high, pixels.max())
    return tuple(_range(low, high))


def _exact_overlay_offset(source, saved_affine, saved_shape):
    """Recover only an exact same-axes voxel crop, without interpolation."""
    if source.affine is None:
        return None
    relative = np.linalg.solve(source.affine, saved_affine)
    if not np.allclose(relative[:3, :3], np.eye(3), atol=1e-5, rtol=0):
        return None
    offset = np.rint(relative[:3, 3]).astype(int)
    if (not np.allclose(relative[:3, 3], offset, atol=1e-4, rtol=0)
            or np.any(offset < 0) or np.any(offset + saved_shape > source.shape)):
        return None
    return tuple(map(int, offset))


def _bounds(mask, offset):
    occupied = [np.flatnonzero(mask.any(axis=tuple(i for i in range(3) if i != axis))) for axis in range(3)]
    if not all(axis.size for axis in occupied):
        return None
    return [[int(axis[0]) + shift, int(axis[-1]) + shift] for axis, shift in zip(occupied, offset)]


def _prepare(paths, value, pet_path, pet_digest, mri_path, mri_digest, pet_full_fov, pet_mask_path=None, pet_mask_digest=None):
    mri, mask, mapped, mapped_support = (nib.load(str(path), mmap=True) for path in paths)
    if len(mri.shape) != 3 or any(
            image.shape != mri.shape or not np.allclose(image.affine, mri.affine, rtol=0, atol=1e-4)
            for image in (mask, mapped, mapped_support)):
        raise ValueError('The saved regional reader grids differ')
    geometry = describe_image(mri)
    saved_affine = np.asarray(geometry['affine_lps'])
    saved_spacing = geometry['spacing_mm'][:2]
    native_mri = _native_volume(mri_path, mri_digest)
    overlay_offset = (0, 0, 0)
    if native_mri:
        overlay_offset = _exact_overlay_offset(native_mri, saved_affine, mri.shape) if geometry['spatial_verified'] else None

    mask_voxels = np.asarray(mask.dataobj) > 0
    mask_slices = np.flatnonzero(mask_voxels.any(axis=(0, 1)))
    if not mask_slices.size:
        raise ValueError('The saved prostate mask is empty')
    x = np.flatnonzero(mask_voxels.any(axis=(1, 2)))
    y = np.flatnonzero(mask_voxels.any(axis=(0, 2)))
    # Only the saved gland's bounds are needed to establish one common color scale.
    gland_box = np.s_[x[0]:x[-1] + 1, y[0]:y[-1] + 1, mask_slices[0]:mask_slices[-1] + 1]
    saved = np.asarray(mapped.dataobj[gland_box])
    support = mask_voxels[gland_box] & (np.asarray(mapped_support.dataobj[gland_box]) > 0) & np.isfinite(saved)
    sample = saved[support]
    positive = sample[sample > 0]
    full_range = _range(sample.min(), sample.max()) if sample.size else [0., 1.]
    robust_range = _range(*np.percentile(positive, [5, 98])) if positive.size else full_range

    window = value.get('window')
    if not isinstance(window, (tuple, list)) or len(window) != 2 or not np.isfinite(window).all():
        window = [0., 1.]
    elif window[1] <= window[0]:
        low = float(window[0])
        high = low + max(1., abs(low) * np.finfo(float).eps)
        window = [low, high] if np.isfinite(high) else [0., 1.]
    width, height, depth = mri_shape = native_mri.shape if native_mri else mri.shape
    saved_default = value.get('default_slice')
    saved_default = int(saved_default if saved_default in mask_slices else mask_slices[len(mask_slices) // 2])
    default = saved_default + overlay_offset[2] if overlay_offset is not None else depth // 2
    if native_mri:
        display_affine, display_axes = native_mri.affine, native_mri.anatomical_axes
    elif geometry['spatial_verified']:
        display_affine, display_axes = saved_affine, geometry['anatomical_axes']
    else:
        display_affine, display_axes = None, None
    native_pet = _native_volume(pet_path, pet_digest)
    native_pet_info = None
    if native_pet:
        try:
            native_pet_info = _native_pet_info(native_pet, value.get('mri_to_pet_lps'), display_affine, mri_shape, default)
        except IMAGE_ERRORS:
            native_pet = None
    metadata = {
        'revision': value['revision'], 'slices': list(range(depth)), 'default_slice': default,
        'width': width, 'height': height, 'crop_origin': [0, 0],
        'spacing': native_mri.spacing[:2] if native_mri else saved_spacing,
        'mri_affine_lps': display_affine.tolist() if display_affine is not None else None,
        'mri_anatomical_axes': display_axes,
        'mri_full_fov': native_mri is not None, 'mri_overlay_available': overlay_offset is not None,
        'mri_overlay_offset': list(overlay_offset or (0, 0, 0)),
        'mri_content_revision': native_mri.revision if native_mri else None,
        'mri_window': window, 'pet_range': robust_range, 'pet_full_range': full_range,
        'empty_signal': not bool(positive.size), 'intensity_label': value.get('intensity_label') or 'PET 摄取值',
        'pet_context': native_pet is not None, 'native_pet': native_pet_info,
        'pet_full_fov': pet_full_fov and native_pet is not None,
    }
    files = {'mri': native_mri.path if native_mri else paths[0]}
    digests = {'mri': mri_digest} if native_mri else {}
    if overlay_offset is not None:
        files.update(mask=paths[1], mapped=paths[2], support=paths[3])
        metadata['mri_bounds'] = _bounds(mask_voxels, overlay_offset)
        metadata['overlay_shape'] = list(mask.shape)
    if native_pet and native_pet_info:
        files['pet'] = native_pet.path
        digests['pet'] = pet_digest
        if pet_mask_path and pet_mask_digest and cached_sha256(pet_mask_path) == pet_mask_digest:
            pet_mask = nib.load(str(pet_mask_path), mmap=True)
            grid = describe_image(pet_mask)
            offset = (_exact_overlay_offset(native_pet, grid['affine_lps'], pet_mask.shape)
                      if pet_mask.ndim == 3 and grid['spatial_verified'] else None)
            if offset is not None:
                native_pet_info['bounds'] = _bounds(np.asarray(pet_mask.dataobj) > 0, offset)
                native_pet_info['mask_offset'] = list(offset)
                native_pet_info['mask_shape'] = list(pet_mask.shape)
                files['pet-mask'] = pet_mask_path
                digests['pet-mask'] = pet_mask_digest
    metadata['local_volumes'] = {role: digests.get(role) or str(file_version(path)) for role, path in files.items()}
    return RegionalVolume(metadata, mri, mask, mapped, mapped_support, frozenset(mask_slices.tolist()),
                          native_mri, native_pet, overlay_offset, files)


def load_regional_volume(paths: tuple[Path, ...], value: dict, pet_path: Path | None, pet_digest: str | None,
                         *, mri_path: Path | None = None, mri_digest: str | None = None, pet_full_fov: bool = False,
                         pet_mask_path: Path | None = None, pet_mask_digest: str | None = None):
    """Cache geometry and proxy headers. Read and serialize only the requested plane."""
    key = (value['revision'], tuple((path, file_version(path)) if path else None for path in (*paths, pet_path, mri_path, pet_mask_path)),
           pet_digest, mri_digest, pet_full_fov, pet_mask_digest)
    with _load_locks[hash(key) % len(_load_locks)]:
        with _cache_lock:
            cached = _cache.get(key)
            if cached is not None:
                _cache.move_to_end(key)
                return cached
        volume = _prepare(paths, value, pet_path, pet_digest, mri_path, mri_digest, pet_full_fov, pet_mask_path, pet_mask_digest)
        with _cache_lock:
            _cache[key] = volume
            while len(_cache) > MAX_CACHE_ENTRIES:
                _cache.popitem(last=False)
        return volume
