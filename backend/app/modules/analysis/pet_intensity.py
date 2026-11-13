"""Explicit SUVbw adapter; never used implicitly by a raw-pixel model."""
from datetime import datetime, timedelta, timezone
import math
import re
import numpy as np
import SimpleITK as sitk
from .contracts import AnalysisError


def _time(date, time, utc_offset=''):
    if not date or not time:
        raise AnalysisError('SUV 换算缺少真实日期/时间，不能使用默认时间')
    try:
        match = re.fullmatch(r'(\d{6})(?:\.(\d{1,6}))?([+-]\d{4})?', time)
        if not re.fullmatch(r'\d{8}', date) or not match:
            raise ValueError('A complete acquisition timestamp is required')
        result = datetime.strptime(date + match[1], '%Y%m%d%H%M%S')
        if match[2]:
            result = result.replace(microsecond=int(match[2].ljust(6, '0')))
        offset = match[3] or utc_offset
        if offset:
            if not re.fullmatch(r'[+-]\d{4}', offset) or int(offset[3:]) >= 60:
                raise ValueError('Invalid timezone offset')
            minutes = int(offset[1:3]) * 60 + int(offset[3:])
            result = result.replace(tzinfo=timezone(timedelta(minutes=minutes if offset[0] == '+' else -minutes)))
        return result
    except ValueError as error:
        raise AnalysisError('SUV 换算的日期/时间格式无效') from error


def _acquisition_time(row):
    value = row.get('acquisition_datetime', '')
    date, time = (value[:8], value[8:]) if value else (row.get('acquisition_date'), row.get('acquisition_time'))
    return _time(date, time, row.get('timezone_offset', ''))


def suv_factor(row):
    if row.get('units') != 'BQML':
        raise AnalysisError('仅能从已确认的 BQML 活度浓度换算 SUVbw')
    weight, dose, half = (row.get(key) for key in ('patient_weight_kg', 'injected_dose_bq', 'half_life_seconds'))
    if any(not isinstance(value, (float, int)) or not math.isfinite(value) or value <= 0 for value in (weight, dose, half)):
        raise AnalysisError('SUV 换算缺少有效体重、注射剂量或核素半衰期')
    correction = row.get('decay_correction')
    if correction not in {'ADMIN', 'START', 'NONE'}:
        raise AnalysisError('SUV 换算的衰变校正基准不明确')
    if correction == 'NONE':
        # An uncorrected frame is integrated over time. A single timestamp is
        # insufficient to infer its effective activity/decay normalization.
        raise AnalysisError('未衰变校正的 PET 需要专用帧定量适配，不能按单一时间推算 SUV')
    if correction in {'ADMIN', 'START'} and 'DECY' not in row.get('corrected_image', []):
        raise AnalysisError('PET 衰变校正标签不完整或矛盾，不能确定 SUV 换算基准')
    elapsed = 0.
    if correction != 'ADMIN':
        # DICOM C.8.9.1.1.5: START is Acquisition Time, not Series Time.
        at = _acquisition_time(row)
        dt = row.get('injection_datetime', '')
        offset = row.get('timezone_offset', '')
        injection = _time(dt[:8], dt[8:], offset) if dt else _time(at.strftime('%Y%m%d'), row.get('injection_time'), offset)
        if not dt and injection.tzinfo is None:
            injection = injection.replace(tzinfo=at.tzinfo)
        if (at.tzinfo is None) != (injection.tzinfo is None):
            raise AnalysisError('注射与采集时间的时区依据不一致，不能推算 SUV')
        if not dt and injection > at:
            injection -= timedelta(days=1)
        elapsed = (at - injection).total_seconds()
        if not 0 <= elapsed <= 24 * 3600:
            raise AnalysisError('注射与扫描时间不合理，请核对日期及跨午夜采集')
    decayed = dose * math.exp(-math.log(2) * elapsed / half)
    return weight * 1000. / decayed


def to_suvbw(image, metadata):
    rows = metadata.get('source_slices', [])
    transform = metadata.get('standardization', {}).get('standard_to_native_index')
    source_from_standard = np.asarray(transform if transform is not None else np.eye(4), dtype=float)
    plane_axis = int(np.argmax(np.abs(source_from_standard[2, :3])))
    indices = np.rint(source_from_standard[2, plane_axis] * np.arange(image.GetSize()[plane_axis]) + source_from_standard[2, 3]).astype(int)
    if len(rows) != len(indices) or sorted(indices.tolist()) != list(range(len(rows))):
        raise AnalysisError('PET 每层强度来源记录不完整，不能换算 SUVbw')
    corrections = {row.get('decay_correction') for row in rows}
    if len(corrections) != 1:
        raise AnalysisError('PET 序列的衰变校正基准不一致')
    if corrections == {'START'} and len({_acquisition_time(row) for row in rows}) != 1:
        raise AnalysisError('PET 各层采集时间不同，需确认共同衰变校正时间后才能换算 SUV')
    factors = np.asarray([suv_factor(rows[index]) for index in indices], dtype=np.float64)
    broadcast = [1, 1, 1]; broadcast[2-plane_axis] = len(factors)
    array = sitk.GetArrayFromImage(image).astype(np.float64) * factors.reshape(broadcast)
    if not np.isfinite(array).all():
        raise AnalysisError('SUV 换算结果含无效数值')
    result = sitk.GetImageFromArray(array); result.CopyInformation(image)
    return result, {'units': 'g/ml', 'normalization': 'body_weight', 'suv_factor_per_slice': factors.tolist(),
                    'rescale_applied_once': True, 'decay_applied_to_injected_dose': True}
