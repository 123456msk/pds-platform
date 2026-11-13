"""Shared image/mask validation at every algorithm boundary."""
from pathlib import Path
import numpy as np
import SimpleITK as sitk
from .contracts import AnalysisError, MaskSet, ZONES


def spatial_image(path: Path, volume: int = 0) -> sitk.Image:
    from app.modules.imaging.spatial import read_spatial_image
    try:
        return read_spatial_image(path, volume)
    except (ValueError, OSError, RuntimeError) as error:
        raise AnalysisError(str(error)) from error


def same_grid(left: sitk.Image, right: sitk.Image) -> bool:
    return left.GetSize() == right.GetSize() and all(np.allclose(a, b, atol=1e-4, rtol=0) for a, b in (
        (left.GetSpacing(), right.GetSpacing()), (left.GetOrigin(), right.GetOrigin()), (left.GetDirection(), right.GetDirection())))


def validate_masks(mask_set: MaskSet) -> dict:
    if set(mask_set.masks) != set(ZONES):
        raise AnalysisError(f"{mask_set.kind} 必须包含 WG、PZ、TZ 三个独立 mask")
    reference = spatial_image(mask_set.image)
    counts, arrays = {}, {}
    for zone in ZONES:
        image = spatial_image(mask_set.masks[zone])
        if not same_grid(image, reference):
            raise AnalysisError(f"{mask_set.kind}/{zone} 的尺寸、方向或空间坐标与影像不一致")
        array = sitk.GetArrayFromImage(image)
        if not np.isin(array, [0, 1]).all():
            raise AnalysisError(f"{mask_set.kind}/{zone} 不是二值 mask")
        counts[zone] = int(np.count_nonzero(array))
        if not counts[zone]:
            raise AnalysisError(f"{mask_set.kind}/{zone} 为空，不能继续预测")
        arrays[zone] = array > 0
    if np.any(arrays['pz'] & arrays['tz']):
        raise AnalysisError(f"{mask_set.kind} 的 PZ 与 TZ 重叠")
    if np.any((arrays['pz'] | arrays['tz']) & ~arrays['wg']):
        raise AnalysisError(f"{mask_set.kind} 的分区 mask 超出完整前列腺 mask")
    return {"voxel_counts": counts, "grid": {"size": list(reference.GetSize()), "spacing": list(reference.GetSpacing()),
        "origin_lps": list(reference.GetOrigin()), "direction_lps": list(reference.GetDirection())}}


def write_image(image: sitk.Image, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    sitk.WriteImage(image, str(path), True)
    return path


def expand_mask(mask: sitk.Image, reference: sitk.Image) -> sitk.Image:
    """Place a cropped mask on its full reference lattice, without interpolation."""
    if not np.allclose(mask.GetDirection(), reference.GetDirection(), atol=1e-5, rtol=0) or not np.allclose(mask.GetSpacing(), reference.GetSpacing(), atol=1e-4, rtol=0):
        raise AnalysisError('掩膜裁剪网格与标准影像不一致')
    offset = np.asarray(reference.TransformPhysicalPointToContinuousIndex(mask.GetOrigin()))
    start = np.rint(offset).astype(int)
    if not np.allclose(offset, start, atol=1e-3, rtol=0) or np.any(start < 0) or np.any(start + mask.GetSize() > reference.GetSize()):
        raise AnalysisError('掩膜范围无法准确放回标准影像')
    output = sitk.Image(reference.GetSize(), sitk.sitkUInt8)
    output.CopyInformation(reference)
    return sitk.Paste(output, sitk.Cast(mask, sitk.sitkUInt8), mask.GetSize(), [0, 0, 0], start.tolist())
