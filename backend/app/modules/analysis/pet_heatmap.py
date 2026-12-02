"""Display-only PET uptake in the original T2WI mask, using saved transforms."""
import numpy as np
import SimpleITK as sitk

from .geometry import same_grid


def map_heatmap(pet, pet_wg, mri, mri_wg, mri_to_pet):
    if not same_grid(pet, pet_wg) or not same_grid(mri, mri_wg):
        raise ValueError('影像与前列腺 Mask 空间不一致')
    matrix = np.asarray(mri_to_pet, dtype=float)
    if (matrix.shape != (4, 4) or not np.isfinite(matrix).all()
            or not np.allclose(matrix[3], [0, 0, 0, 1])
            or abs(np.linalg.det(matrix[:3, :3])) < 1e-8):
        raise ValueError('空间变换无效或不可逆')
    transform = sitk.AffineTransform(3)
    transform.SetMatrix(matrix[:3, :3].ravel().tolist())
    transform.SetTranslation(matrix[:3, 3].tolist())
    pixels = sitk.GetArrayViewFromImage(pet)
    valid = sitk.GetArrayViewFromImage(pet_wg) > 0
    target_mask = sitk.GetArrayViewFromImage(mri_wg) > 0
    if not valid.any() or not target_mask.any():
        raise ValueError('前列腺 Mask 为空，无法生成热力图')
    np.isfinite(pixels, out=valid, where=valid)
    if not valid.any():
        raise ValueError('PET Mask 内没有有效的摄取数据')

    # MRI->PET is the pull transform: for every MRI voxel, sample its PET point.
    # Normalize by interpolated support so bright pixels outside the PET mask
    # never bleed into the gland and padding zeros do not darken the boundary.
    # Keep the source storage type; ITK evaluates linear interpolation in
    # floating point and writes double-precision results below.
    masked = np.zeros_like(pixels)
    np.copyto(masked, pixels, where=valid)
    source = sitk.GetImageFromArray(masked)
    del masked
    source.CopyInformation(pet)
    valid_image = sitk.GetImageFromArray(valid.view(np.uint8))
    valid_image.CopyInformation(pet)
    resample = sitk.ResampleImageFilter()
    resample.SetReferenceImage(mri)
    resample.SetTransform(transform)
    # The API, viewer and local inference can share this machine.
    resample.SetNumberOfWorkUnits(min(resample.GetNumberOfThreads(), 4))
    resample.SetInterpolator(sitk.sitkLinear)
    resample.SetOutputPixelType(sitk.sitkFloat64)
    mapped = resample.Execute(source)
    del source
    # ITK interpolates the uint8 validity samples in floating point. A
    # full-size float64 copy of the binary mask is unnecessary.
    weight_image = resample.Execute(valid_image)
    resample.SetInterpolator(sitk.sitkNearestNeighbor)
    resample.SetOutputPixelType(sitk.sitkUInt8)
    nearest = resample.Execute(valid_image)
    weights = sitk.GetArrayViewFromImage(weight_image)
    support = target_mask & (sitk.GetArrayViewFromImage(nearest) > 0) & (weights > 1e-8)
    if not support.any():
        raise ValueError('PET 摄取范围未覆盖 T2WI 前列腺 Mask，请检查对齐结果')
    values = np.zeros(target_mask.shape, dtype=np.float64)
    np.divide(sitk.GetArrayViewFromImage(mapped), weights, out=values, where=support)
    image = sitk.GetImageFromArray(values); image.CopyInformation(mri)
    support_image = sitk.GetImageFromArray(support.astype(np.uint8)); support_image.CopyInformation(mri)
    samples = pixels[valid]
    empty = bool(np.max(samples) <= 0)
    levels = [0., 1.] if empty else [min(0., float(np.min(samples))), float(np.max(samples))]
    # One range for the entire volume, derived from original PET values.
    peak_by_slice = np.max(values, where=support, initial=-np.inf, axis=(1, 2))
    mapped_count = int(support.sum())
    default_slice = int(np.argmax(peak_by_slice)) if not empty else int(np.argmax(support.sum(axis=(1, 2))))
    total = int(target_mask.sum())
    return image, support_image, {
        'heatmap_range': levels, 'default_slice': default_slice, 'empty_signal': empty,
        'mask_voxel_count': total, 'mapped_mask_voxel_count': mapped_count,
        'coverage_fraction': float(mapped_count / total),
        'display_interpolation': 'masked-linear', 'intensity_label': '源 PET 摄取值',
    }


def palette_rgb(normalized):
    """Continuous blue-cyan-green-yellow-red; these are intensity colors, not grades."""
    anchors = np.asarray([[0, 0, 255], [0, 255, 255], [0, 255, 0], [255, 255, 0], [255, 0, 0]], dtype=float)
    position = np.clip(np.nan_to_num(normalized), 0, 1) * 4
    index = np.minimum(position.astype(np.int64), 3)
    fraction = (position - index)[..., None]
    return anchors[index] * (1 - fraction) + anchors[index + 1] * fraction


def render_heatmap_slice(pixels, mask, uptake, support, window, levels,
                         opacity=.5, show_heatmap=True, show_outline=True):
    if not np.isfinite([*window, *levels, opacity]).all() or levels[1] <= levels[0] or not 0 <= opacity <= 1:
        raise ValueError('显示色标范围或透明度无效')
    if any(np.shape(value) != np.shape(pixels) for value in (mask, uptake, support)):
        raise ValueError('热力图与切片尺寸不一致')
    mask = np.asarray(mask, dtype=bool)
    gray = np.clip((np.nan_to_num(pixels) - window[0]) / max(window[1] - window[0], 1e-8), 0, 1) * 255
    rgb = np.repeat(gray[:, :, None], 3, axis=2)
    if show_heatmap and opacity:
        visible = mask & np.asarray(support, dtype=bool) & np.isfinite(uptake)
        colors = palette_rgb((np.asarray(uptake)[visible] - levels[0]) / (levels[1] - levels[0]))
        rgb[visible] = (1 - opacity) * rgb[visible] + opacity * colors
    if show_outline:
        padded = np.pad(mask, 1, constant_values=False)
        interior = (mask & padded[:-2, 1:-1] & padded[2:, 1:-1]
                    & padded[1:-1, :-2] & padded[1:-1, 2:])
        rgb[mask & ~interior] = [205, 230, 245]
    return np.clip(rgb, 0, 255).astype(np.uint8)
