"""V1 landmark mapping, isolated from jobs and filesystem persistence."""
import math
import numpy as np
import SimpleITK as sitk
from .ct_detection import find_femoral_heads_hu
from .mri_detection import find_femoral_heads_from_mask
from app.modules.analysis.contracts import AnalysisError

MRI_CONFIG = {
    "CENTER_BAND_RATIO": 0.3,
    "MIN_AREA": 1500,
    "ERODE_ITERATIONS": 1,
    "FEMORAL_HEAD_DIAMETER_MM_RANGE": (35, 60),
    "PIXEL_SPACING_FALLBACK": (0.7, 0.7),
    "VERTICAL_CROP": (0.3, 0.6),
    "HORIZONTAL_CROP": (0.25, 0.75),
}


CT_CONFIG = {
    "FEMORAL_HEAD_DIAMETER_MM_RANGE": (40, 55),
    "DEFAULT_PIXEL_SPACING": 0.976,
    "MIN_CT_SLICE_INDEX": 300,
    "BONE_THRESHOLD_HU": 220,
    "MIN_BONE_AREA_PIXELS": 500,
    "MORPH_KERNEL_SIZE": (7, 7),
    "MORPH_ITERATIONS": 3,
    "SOFT_TISSUE_WINDOW": (50, 400),
    "BONE_WINDOW_HOUGH": (400, 1800),
    "HOUGH_CIRCLES_PARAMS": {"dp": 1, "minDist": 1, "param1": 80, "param2": 20},
}




def _representative_center(points: list[tuple[float, float]]) -> tuple[float, float] | None:
    if not points:
        return None
    values = np.asarray(points, dtype=np.float32)
    if len(values) == 1:
        return tuple(map(float, values[0]))
    span = values.max(axis=0) - values.min(axis=0)
    radius = max(25.0, float(np.linalg.norm(span)) * 0.10)
    distances = np.linalg.norm(values[:, None, :] - values[None, :, :], axis=-1)
    best = int((distances <= radius).sum(axis=1).argmax())
    cluster = values[distances[best] <= radius]
    centroid = cluster.mean(axis=0)
    nearest = int(np.linalg.norm(values - centroid, axis=1).argmin())
    return tuple(map(float, values[nearest]))


def _detect_mri_centers(image: sitk.Image, checkpoint=lambda: None, diagnostics=None):
    left, right = [], []
    slices = []
    for index, array in enumerate(sitk.GetArrayViewFromImage(image)):
        checkpoint()
        detections, _ = find_femoral_heads_from_mask(array, MRI_CONFIG)
        slices.append({'crop_index': index, 'detected_sides': [result.get('side', '') for result in detections or []]})
        for result in detections or []:
            center = result.get("center")
            side = result.get("side", "").lower()
            if center is not None and side == "left":
                left.append(center)
            elif center is not None and side == "right":
                right.append(center)
    centers = (_representative_center(left), _representative_center(right))
    if diagnostics is not None:
        diagnostics.update(slices=slices, left_detection_count=len(left), right_detection_count=len(right))
    if centers[0] is None or centers[1] is None:
        raise AnalysisError('MRI 范围内未检测到双侧股骨头中心。请查看当前影像层号对应的范围，确认包含双侧股骨头；原 DICOM 文件编号不等于当前层号。')
    return centers


def _detect_ct_centers(image: sitk.Image, checkpoint=lambda: None, diagnostics=None):
    left, right = [], []
    slices = []
    for index, array in enumerate(sitk.GetArrayViewFromImage(image)):
        checkpoint()
        detail = {'crop_index': index}
        detections, _ = find_femoral_heads_hu(array, image.GetSpacing()[0], CT_CONFIG, detail)
        slices.append(detail)
        for result in detections or []:
            center = result.get("center")
            side = result.get("side", "")
            if center is not None and side == "左侧":
                left.append(center)
            elif center is not None and side == "右侧":
                right.append(center)
    centers = (_representative_center(left), _representative_center(right))
    reasons = {reason: sum(value.get('reason') == reason for value in slices)
               for reason in sorted({value.get('reason') for value in slices})}
    if diagnostics is not None:
        diagnostics.update(slices=slices, reasons=reasons,
                           left_detection_count=len(left), right_detection_count=len(right))
    if centers[0] is None or centers[1] is None:
        descriptions = {'insufficient_bone_fragments': '骨轮廓不足', 'missing_bilateral_bone': '缺少双侧骨轮廓',
                        'no_bilateral_circles': '未检出双侧圆形骨轮廓'}
        summary = '、'.join(f'{descriptions.get(reason, reason)} {count} 层' for reason, count in reasons.items())
        raise AnalysisError(f'CT 范围内未检测到双侧股骨头中心（{summary}）。请查看影像，确认当前层号范围位于盆腔且包含双侧股骨头；原 DICOM 文件编号不等于当前层号。若范围正确，请核查 HU 单位、像素间距或更换配准模型。')
    return centers


def _similarity_transform(mri_centers, ct_centers) -> np.ndarray:
    vector_mri = np.subtract(mri_centers[1], mri_centers[0]).astype(np.float64)
    vector_ct = np.subtract(ct_centers[1], ct_centers[0]).astype(np.float64)
    length_mri = np.linalg.norm(vector_mri)
    length_ct = np.linalg.norm(vector_ct)
    if length_mri < 1e-6 or length_ct < 1e-6:
        raise RuntimeError("股骨头中心点重合，无法计算 MRI→CT 变换。")
    scale = length_ct / length_mri
    angle = math.atan2(vector_ct[1], vector_ct[0]) - math.atan2(vector_mri[1], vector_mri[0])
    rotation = np.array(
        [[math.cos(angle), -math.sin(angle)], [math.sin(angle), math.cos(angle)]],
        dtype=np.float64,
    )
    mri_midpoint = np.mean(np.asarray(mri_centers, dtype=np.float64), axis=0)
    ct_midpoint = np.mean(np.asarray(ct_centers, dtype=np.float64), axis=0)
    matrix = scale * rotation
    translation = ct_midpoint - matrix @ mri_midpoint
    return np.hstack([matrix, translation.reshape(2, 1)]).astype(np.float32)






