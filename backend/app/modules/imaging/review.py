"""Shared checks for individual and batch series review."""
import nibabel as nib
from app.core import storage

SUPPORTED_TYPES = {'T2WI', 'DWI', 'ADC', 'CT', 'PET'}


def supports_analysis_shape(shape, *, allow_multiple_frames):
    return len(shape) == 3 or (len(shape) == 4 and (shape[3] == 1 or allow_multiple_frames))


def review_issue(series) -> str:
    if series.parse_status != 'ready':
        return series.error or '影像仍在解析，请等待处理完成'
    if series.series_type not in SUPPORTED_TYPES:
        return '请先选择正确的序列类型'
    if series.conversion_status != 'ready' or not series.nifti_path:
        return series.conversion_error or '影像仍在转换，请等待处理完成'
    try:
        shape = nib.load(str(storage.absolute_path(series.volume_id, series.nifti_path))).shape
        if not supports_analysis_shape(shape, allow_multiple_frames=series.series_type == 'DWI'):
            return '影像维度不支持，请核对序列'
        if any(size <= 0 for size in shape):
            return '影像没有有效切片'
        from .storage import model_input_metadata
        geometry = model_input_metadata(series).get('geometry', {})
        if not geometry.get('spatial_verified'):
            return '；'.join(geometry.get('issues', ['影像空间信息未核验']))
    except (OSError, ValueError, nib.filebasedimages.ImageFileError, storage.StorageError):
        return '影像文件不可读取，请重新导入'
    return ''
