from pathlib import Path
from app.models import ImagingSeries
from app.modules.reading.streaming import raw_path, reading_volume, version
from .windowing import ct_window_grayscale

def _dicom_slice_png(path: Path, series: ImagingSeries) -> bytes | None:
    """用 SimpleITK 读取 DICOM 单帧并转 PNG。"""
    try:
        import SimpleITK as sitk

        image = sitk.ReadImage(str(path))
        array = sitk.GetArrayFromImage(image)[0]
        # GDCM applies the DICOM rescale slope and intercept during decoding.
        return _array_to_png(array, {} if series.modality == 'CT' else None)
    except Exception:
        return None


def _nifti_slice_png(path: Path, index: int, series: ImagingSeries) -> bytes | None:
    try:
        import nibabel as nib
        import numpy as np

        revision = version(path)
        with reading_volume(revision):
            image = nib.load(str(raw_path(path, revision)))
            data = image.dataobj
            if len(data.shape) == 3:
                slice_array = data[:, :, min(index, data.shape[2] - 1)]
            elif len(data.shape) == 4:
                slice_array = data[:, :, min(index, data.shape[2] - 1), 0]
            else:
                slice_array = np.asanyarray(data)
            if revision != version(path):
                return None
        # NIfTI stores x,y; PNG rows are y,x. Standard LPI needs no extra flip.
        if slice_array.ndim == 2:
            slice_array = slice_array.T
        ct_intensity = None
        if series.modality == 'CT':
            ct_intensity = {}
            if series.file_format == 'nifti':
                from .storage import model_input_metadata
                ct_intensity = model_input_metadata(series).get('intensity') or {}
        return _array_to_png(slice_array, ct_intensity)
    except Exception:
        return None


def _array_to_png(array, ct_intensity: dict | None = None) -> bytes | None:
    """生成内存 PNG，避免每次预览在影像卷中永久留下新文件。"""
    try:
        import numpy as np
        from PIL import Image
        from io import BytesIO

        arr = np.asarray(array, dtype=np.float32)
        if arr.size == 0:
            return None
        finite = arr[np.isfinite(arr)]
        if finite.size == 0:
            return None
        if ct_intensity is not None:
            arr = ct_window_grayscale(arr, ct_intensity)
        else:
            lo, hi = float(finite.min()), float(finite.max())
            if hi > lo:
                arr = (arr - lo) / (hi - lo)
            else:
                arr = np.zeros_like(arr)
            arr = (np.clip(arr, 0, 1) * 255.0).astype(np.uint8)
        image = Image.fromarray(arr)
        out = BytesIO()
        image.save(out, format="PNG")
        return out.getvalue()
    except Exception:
        return None


