"""Header-only provenance. Original archives are never renamed or rewritten."""
from functools import lru_cache
from pathlib import Path
import zipfile
import math

import numpy as np
import pydicom


def _number(ds, key, default=None):
    try:
        result = float(getattr(ds, key, default))
        return result if math.isfinite(result) else default
    except (TypeError, ValueError):
        return default


def header_record(ds, filename):
    for key in ('RescaleSlope', 'RescaleIntercept'):
        if hasattr(ds, key) and _number(ds, key) is None:
            raise ValueError(f'DICOM {key} 不是有限数值')
    radiopharmaceutical = next(iter(getattr(ds, 'RadiopharmaceuticalInformationSequence', [])), None)
    corrected = getattr(ds, 'CorrectedImage', [])
    corrected = [corrected] if isinstance(corrected, str) else list(corrected)
    result = {'filename': filename, 'sop_instance_uid': str(getattr(ds, 'SOPInstanceUID', '')),
        'frame_of_reference_uid': str(getattr(ds, 'FrameOfReferenceUID', '')),
        'instance_number': _number(ds, 'InstanceNumber'),
        'position_lps': [float(v) for v in getattr(ds, 'ImagePositionPatient', [])],
        'orientation_lps': [float(v) for v in getattr(ds, 'ImageOrientationPatient', [])],
        'slope': _number(ds, 'RescaleSlope', 1.), 'intercept': _number(ds, 'RescaleIntercept', 0.),
        'units': str(getattr(ds, 'Units', '')), 'decay_correction': str(getattr(ds, 'DecayCorrection', '')),
        'corrected_image': corrected,
        'patient_weight_kg': _number(ds, 'PatientWeight'),
        'acquisition_datetime': str(getattr(ds, 'AcquisitionDateTime', '')),
        'acquisition_date': str(getattr(ds, 'AcquisitionDate', '')),
        'acquisition_time': str(getattr(ds, 'AcquisitionTime', '')),
        'timezone_offset': str(getattr(ds, 'TimezoneOffsetFromUTC', '')),
        'series_date': str(getattr(ds, 'SeriesDate', '')), 'series_time': str(getattr(ds, 'SeriesTime', ''))}
    if radiopharmaceutical is not None:
        result.update(injected_dose_bq=_number(radiopharmaceutical, 'RadionuclideTotalDose'),
            half_life_seconds=_number(radiopharmaceutical, 'RadionuclideHalfLife'),
            injection_datetime=str(getattr(radiopharmaceutical, 'RadiopharmaceuticalStartDateTime', '')),
            injection_time=str(getattr(radiopharmaceutical, 'RadiopharmaceuticalStartTime', '')))
    return result


def summarize(records):
    frames = {row['frame_of_reference_uid'] for row in records}
    frame = next(iter(frames)) if len(frames) == 1 else ''
    first = records[0] if records else {}
    orientation = first.get('orientation_lps', [])
    if len(orientation) == 6 and all(len(row['position_lps']) == 3 for row in records):
        normal = np.cross(orientation[:3], orientation[3:])
        records = sorted(records, key=lambda row: float(np.dot(row['position_lps'], normal)))
    return {'source_format': 'dicom', 'frame_of_reference_uid': frame,
            'reference_id': f'dicom:{frame}' if frame else '', 'source_slices': records,
            'dicom_intensity': {'stored_space': 'stored_pixels', 'converted_space': 'rescaled',
                'units': sorted({row['units'] for row in records}),
                'per_slice_rescale': True, 'suv_converted': False}}


def from_paths(paths):
    return summarize([header_record(pydicom.dcmread(str(path), stop_before_pixels=True), Path(path).name) for path in paths])


@lru_cache(maxsize=64)
def _archive_headers(path, size, modified):
    records = []
    with zipfile.ZipFile(path) as archive:
        for member in archive.infolist():
            if member.is_dir() or not member.filename.lower().endswith(('.dcm', '.ima')):
                continue
            with archive.open(member) as handle:
                records.append(header_record(pydicom.dcmread(handle, stop_before_pixels=True), member.filename))
    return summarize(records)


def from_archive(path: Path):
    stat = path.stat()
    return _archive_headers(str(path.resolve()), stat.st_size, stat.st_mtime_ns)
