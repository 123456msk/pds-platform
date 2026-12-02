"""Locations of high-uptake regions on an existing, continuous PET display map.

The positions describe the mapped image, not cancer grades or biopsy decisions.
Nothing here changes the original PET, MRI, masks, or model inference settings.
"""
import numpy as np
import SimpleITK as sitk
from PIL import Image, ImageDraw, ImageFont

from .geometry import same_grid

TARGET_METHOD = 'mapped-pet-high-uptake-components-v1'
TARGET_PARAMETERS = {'percentile': 90, 'minimum_volume_mm3': 20, 'maximum_targets': 10}


def locate_targets(heatmap, support, mri_to_pet):
    """Find one reproducible peak per high-uptake component in MRI space."""
    if heatmap.GetDimension() != 3 or support.GetDimension() != 3 or not same_grid(heatmap, support):
        raise ValueError('热力图与有效覆盖范围的空间坐标不一致')
    matrix = np.asarray(mri_to_pet, dtype=np.float64)
    if (matrix.shape != (4, 4) or not np.isfinite(matrix).all()
            or not np.allclose(matrix[3], [0, 0, 0, 1])
            or abs(np.linalg.det(matrix[:3, :3])) < 1e-8):
        raise ValueError('MRI 到 PET 的空间变换无效')
    supported = sitk.GetArrayViewFromImage(support)
    axes = [np.flatnonzero(supported.any(axis=axis)) for axis in ((1, 2), (0, 2), (0, 1))]
    if any(not len(axis) for axis in axes):
        return []
    offset_z, offset_y, offset_x = (int(axis[0]) for axis in axes)
    region = tuple(slice(int(axis[0]), int(axis[-1]) + 1) for axis in axes)
    pixels = sitk.GetArrayViewFromImage(heatmap)[region]
    valid = (supported[region] > 0) & np.isfinite(pixels) & (pixels > 0)
    samples = pixels[valid]
    if not samples.size:
        return []
    median = float(np.median(samples))
    if float(np.ptp(samples)) <= max(abs(median), 1.) * 1e-6:
        return []
    threshold = float(np.percentile(samples, TARGET_PARAMETERS['percentile']))
    selected = sitk.GetImageFromArray((valid & (pixels >= threshold) & (pixels > median)).astype(np.uint8))
    selected.SetSpacing(heatmap.GetSpacing())
    components = sitk.ConnectedComponent(selected, False)
    stats = sitk.LabelShapeStatisticsImageFilter()
    stats.Execute(components)
    labels = sitk.GetArrayViewFromImage(components)
    locations = []
    for label in stats.GetLabels():
        volume = float(stats.GetPhysicalSize(label))
        if volume < TARGET_PARAMETERS['minimum_volume_mm3']:
            continue
        x, y, z, width, height, depth = stats.GetBoundingBox(label)
        region = np.s_[z:z + depth, y:y + height, x:x + width]
        values = np.where(labels[region] == label, pixels[region], -np.inf)
        local = np.unravel_index(int(np.argmax(values)), values.shape)
        cropped_peak = (int(z + local[0]), int(y + local[1]), int(x + local[2]))
        peak = float(pixels[cropped_peak])
        peak_zyx = (cropped_peak[0] + offset_z, cropped_peak[1] + offset_y, cropped_peak[2] + offset_x)
        index = tuple(reversed(peak_zyx))
        point = np.asarray(heatmap.TransformIndexToPhysicalPoint(index), dtype=np.float64)
        pet_point = (matrix @ np.r_[point, 1.])[:3]
        locations.append((peak, peak_zyx, {
            'slice': peak_zyx[0], 'mri_index': list(index),
            'target_lps_mm': point.tolist(), 'pet_lps_mm': pet_point.tolist(),
            'peak_value': peak, 'volume_mm3': round(volume, 4), 'included': True,
        }))
    # MRI z/y/x order resolves equal peaks deterministically, independent of
    # connected-component traversal or future changes to its label numbering.
    locations.sort(key=lambda item: (-item[0], item[1]))
    return [{'id': f'T{number:02d}', **item[2]}
            for number, item in enumerate(locations[:TARGET_PARAMETERS['maximum_targets']], 1)]


def render_target_markers(rgb, targets, slice_index, selected=''):
    """Add small hollow markers; preserve the color at each actual target voxel."""
    pixels = np.asarray(rgb)
    if pixels.ndim != 3 or pixels.shape[2] != 3 or pixels.dtype != np.uint8:
        raise ValueError('靶点标记需要 uint8 RGB 切片')
    image = Image.fromarray(pixels.copy())
    draw, font = ImageDraw.Draw(image), ImageFont.load_default()
    width, height = image.size
    centers = []
    for target in targets:
        if not target.get('included', True) or target.get('slice') != slice_index:
            continue
        point = np.asarray(target.get('mri_index', []), dtype=float)
        if point.shape != (3,) or not np.isfinite(point).all():
            continue
        x, y = int(round(point[0])), int(round(point[1]))
        if not 0 <= x < width or not 0 <= y < height:
            continue
        centers.append((y, x))
        identifier = str(target.get('id', ''))
        active = identifier == selected
        radius = 7 if active else 5
        color = (255, 255, 255) if active else (255, 220, 90)
        # Black outer edges keep the thin marker readable on both hot and cold
        # colors. The center remains untouched so the uptake is still visible.
        draw.ellipse((x-radius, y-radius, x+radius, y+radius), outline=(0, 0, 0), width=3)
        draw.ellipse((x-radius+1, y-radius+1, x+radius-1, y+radius-1), outline=color, width=1)
        for a, b in [((x-radius-4, y), (x-radius-1, y)), ((x+radius+1, y), (x+radius+4, y)),
                     ((x, y-radius-4), (x, y-radius-1)), ((x, y+radius+1), (x, y+radius+4))]:
            draw.line((a, b), fill=(0, 0, 0), width=3)
            draw.line((a, b), fill=color, width=1)
        if identifier:
            bounds = draw.textbbox((0, 0), identifier, font=font)
            text_width, text_height = bounds[2]-bounds[0], bounds[3]-bounds[1]
            text_x = x + radius + 5
            if text_x + text_width >= width:
                text_x = max(1, x-radius-5-text_width)
            text_y = min(max(0, y-radius-2), max(0, height-text_height-2))
            draw.text((text_x, text_y), identifier, font=font, fill=color, stroke_width=1, stroke_fill=(0, 0, 0))
    result = np.asarray(image).copy()
    # Near image edges or neighboring markers, label glyphs can overlap another
    # target. Always retain every actual peak voxel's original display color.
    for y, x in centers:
        result[y, x] = pixels[y, x]
    return result
