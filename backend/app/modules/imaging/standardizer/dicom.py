"""DICOM geometry/grouping independent of the web application and database."""
from __future__ import annotations

from collections import defaultdict
from contextlib import ExitStack
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
import hashlib
import json
import math
import shutil
import tempfile

import nibabel as nib
import numpy as np
import pydicom

from .core import StandardizationError, _atomic_image, canonicalize_image, sha256_file


def _sequence(dataset, key):
    values = getattr(dataset, key, None)
    return values[0] if values else None


def _attribute(dataset, frame, shared, sequence, name, default=None):
    for owner in (frame, shared):
        item = _sequence(owner, sequence) if owner is not None else None
        if item is not None and hasattr(item, name):
            return getattr(item, name)
    return getattr(dataset, name, default)


def _finite(value, name, default=None):
    if value is None and default is not None:
        return default
    try:
        value = float(value)
        if not math.isfinite(value):
            raise ValueError()
        return value
    except (TypeError, ValueError):
        raise StandardizationError(f'Missing or invalid DICOM {name}') from None


def _optional_number(value):
    """Invalid optional quantitation tags remain missing, never JSON NaN."""
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def _vector(value, length, name):
    try:
        result = tuple(float(v) for v in value)
        if len(result) != length or not all(math.isfinite(v) for v in result):
            raise ValueError()
        return result
    except (TypeError, ValueError):
        raise StandardizationError(f'Missing or invalid DICOM {name}') from None


def _resolution(values):
    """Decimal-string precision, capped when validating a regular grid later."""
    try:
        return [float(Decimal(10) ** Decimal(str(value)).as_tuple().exponent) for value in values]
    except (ValueError, InvalidOperation, TypeError):
        return [0., 0., 0.]


def _diffusion(ds, frame, shared):
    item = next((value for value in (_sequence(frame, 'MRDiffusionSequence') if frame else None,
        _sequence(shared, 'MRDiffusionSequence') if shared else None, _sequence(ds, 'MRDiffusionSequence')) if value is not None), ds)
    value = getattr(item, 'DiffusionBValue', None)
    gradient = getattr(_sequence(item, 'DiffusionGradientDirectionSequence') or item, 'DiffusionGradientOrientation', None)
    origin = 'DICOM MR Diffusion' if value is not None else ''
    if value is None and str(getattr(ds, 'Manufacturer', '')).upper().startswith('SIEMENS'):
        try:
            block = ds.private_block(0x0019, 'SIEMENS MR HEADER', create=False)
            element = ds.get(block.get_tag(0x0C))
            if element is not None:
                value = element.value
                grad = ds.get(block.get_tag(0x0E)); gradient = grad.value if grad else None
                origin = 'SIEMENS MR HEADER'
        except KeyError:
            pass
    b_value = _finite(value, 'DiffusionBValue') if value is not None else None
    if b_value is not None and b_value < 0:
        raise StandardizationError('Negative diffusion b-value')
    return b_value, _vector(gradient, 3, 'DiffusionGradientOrientation') if gradient is not None else (), origin


@dataclass
class Frame:
    path: Path
    frame: int
    header: dict
    group: tuple


@dataclass(frozen=True)
class DicomHeader:
    study_uid: str
    series_uid: str
    sop_uid: str
    patient_id: str
    description: str
    modality: str
    bits: int
    signed: int
    frames: list[Frame]


@dataclass(frozen=True)
class ArchivedSource:
    member: str
    sha256: str
    version: tuple[int, int, int, int, int]
    crc32: int = 0

    def fingerprint(self) -> dict:
        if self.sha256:
            return {'path': self.member, 'sha256': self.sha256}
        return {'path': self.member, 'crc32': f'{self.crc32:08x}', 'size_bytes': self.version[0]}


def source_version(path: Path) -> tuple[int, int, int, int, int]:
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_dev, stat.st_ino


def identify_dicom(path: Path):
    """Header-only discovery, including extensionless files; non-images return None."""
    try:
        ds = pydicom.dcmread(path, stop_before_pixels=True, force=True)
    except Exception:
        return None
    if not all(getattr(ds, key, None) for key in ('StudyInstanceUID', 'SeriesInstanceUID', 'SOPInstanceUID', 'Rows', 'Columns')):
        return None
    return ds


def read_frames(path: Path, ds=None):
    ds = ds if ds is not None else identify_dicom(path)
    if ds is None:
        raise StandardizationError(f'Not a supported DICOM image: {path.name}')
    if int(getattr(ds, 'SamplesPerPixel', 1)) != 1:
        raise StandardizationError('Color DICOM images are not scalar model volumes')
    photometric = str(getattr(ds, 'PhotometricInterpretation', ''))
    if photometric not in ('MONOCHROME1', 'MONOCHROME2'):
        raise StandardizationError('Unsupported DICOM photometric interpretation')
    count = int(getattr(ds, 'NumberOfFrames', 1))
    per_frame = getattr(ds, 'PerFrameFunctionalGroupsSequence', [])
    shared = _sequence(ds, 'SharedFunctionalGroupsSequence')
    if count > 1 and len(per_frame) != count:
        raise StandardizationError('Multiframe DICOM lacks per-frame physical geometry')
    records = []
    for index in range(count):
        frame = per_frame[index] if per_frame else None
        raw_position = _attribute(ds, frame, shared, 'PlanePositionSequence', 'ImagePositionPatient')
        position = _vector(raw_position, 3, 'ImagePositionPatient')
        orientation = _vector(_attribute(ds, frame, shared, 'PlaneOrientationSequence', 'ImageOrientationPatient'), 6, 'ImageOrientationPatient')
        spacing = _vector(_attribute(ds, frame, shared, 'PixelMeasuresSequence', 'PixelSpacing'), 2, 'PixelSpacing')
        if min(spacing) <= 0:
            raise StandardizationError('DICOM pixel spacing must be positive')
        slope = _finite(_attribute(ds, frame, shared, 'PixelValueTransformationSequence', 'RescaleSlope', 1.), 'RescaleSlope')
        intercept = _finite(_attribute(ds, frame, shared, 'PixelValueTransformationSequence', 'RescaleIntercept', 0.), 'RescaleIntercept')
        b_value, gradient, diffusion_source = _diffusion(ds, frame, shared)
        content = _sequence(frame, 'FrameContentSequence') if frame else None
        temporal = str(getattr(content, 'TemporalPositionIndex', getattr(ds, 'TemporalPositionIdentifier', '')))
        acquisition = str(getattr(content, 'FrameAcquisitionNumber', getattr(ds, 'AcquisitionNumber', '')))
        image_type = tuple(str(v) for v in getattr(ds, 'ImageType', []))
        corrected = getattr(ds, 'CorrectedImage', [])
        corrected = [corrected] if isinstance(corrected, str) else list(corrected)
        record = {'filename': path.name, 'frame_index': index, 'frame_count': count,
            'instance_number': str(getattr(ds, 'InstanceNumber', '')).strip() or None,
            'sop_instance_uid': str(ds.SOPInstanceUID),
            'position_lps': list(position), 'orientation_lps': list(orientation), 'pixel_spacing': list(spacing),
            'position_resolution_mm': _resolution(raw_position),
            'rows': int(ds.Rows), 'columns': int(ds.Columns), 'slope': slope, 'intercept': intercept,
            'units': str(getattr(ds, 'Units', '')), 'photometric_interpretation': photometric,
            'frame_of_reference_uid': str(getattr(ds, 'FrameOfReferenceUID', '')),
            'b_value_s_per_mm2': b_value, 'gradient_orientation_lps': list(gradient),
            'diffusion_metadata_source': diffusion_source, 'temporal_position': temporal,
            'acquisition_number': acquisition, 'echo_number': str(getattr(ds, 'EchoNumbers', '')),
            'image_type': list(image_type),
            'decay_correction': str(getattr(ds, 'DecayCorrection', '')), 'corrected_image': corrected,
            'patient_weight_kg': _optional_number(getattr(ds, 'PatientWeight', None)),
            'acquisition_datetime': str(getattr(ds, 'AcquisitionDateTime', '')),
            'acquisition_date': str(getattr(ds, 'AcquisitionDate', '')),
            'acquisition_time': str(getattr(ds, 'AcquisitionTime', '')),
            'timezone_offset': str(getattr(ds, 'TimezoneOffsetFromUTC', ''))}
        pharma = _sequence(ds, 'RadiopharmaceuticalInformationSequence')
        if pharma is not None:
            for attr, key in [('RadionuclideTotalDose', 'injected_dose_bq'), ('RadionuclideHalfLife', 'half_life_seconds')]:
                record[key] = _optional_number(getattr(pharma, attr, None))
            record.update(injection_datetime=str(getattr(pharma, 'RadiopharmaceuticalStartDateTime', '')),
                injection_time=str(getattr(pharma, 'RadiopharmaceuticalStartTime', '')))
        records.append(Frame(path, index, record, (b_value, gradient, temporal, acquisition,
            str(getattr(ds, 'EchoNumbers', '')), image_type)))
    return records


def describe_dicom_header(path: Path, ds) -> DicomHeader:
    if not all(getattr(ds, key, None) for key in ('StudyInstanceUID', 'SeriesInstanceUID', 'SOPInstanceUID', 'Rows', 'Columns')):
        raise StandardizationError(f'Invalid DICOM file: {path.name}')
    return DicomHeader(
        study_uid=str(ds.StudyInstanceUID), series_uid=str(ds.SeriesInstanceUID),
        sop_uid=str(ds.SOPInstanceUID), patient_id=str(getattr(ds, 'PatientID', '')),
        description=str(getattr(ds, 'SeriesDescription', '')), modality=str(getattr(ds, 'Modality', '')),
        bits=int(getattr(ds, 'BitsStored', getattr(ds, 'BitsAllocated', 0))),
        signed=int(getattr(ds, 'PixelRepresentation', 0)), frames=read_frames(path, ds),
    )


def enrich_source_slices(metadata: dict, source_records: list[dict]) -> bool:
    """Refresh source labels by SOP/frame identity without changing voxels or order."""
    indexed = {(row['sop_instance_uid'], int(row.get('frame_index', 0))): row for row in source_records}
    previous = metadata.get('source_slices') or []
    if len(indexed) != len(source_records) or len(previous) != len(source_records):
        raise StandardizationError('Source frame identifiers do not match the stored conversion record')
    updates = []
    seen = set()
    for row in previous:
        key = (row.get('sop_instance_uid'), int(row.get('frame_index', 0)))
        current = indexed.get(key)
        if key in seen or current is None or (current['frame_count'] > 1 and 'frame_index' not in row):
            raise StandardizationError('Stored source frames cannot be matched unambiguously')
        seen.add(key)
        for field in ('position_lps', 'orientation_lps'):
            if field in row and not np.allclose(row[field], current[field], atol=1e-5, rtol=0):
                raise StandardizationError('Stored source geometry disagrees with DICOM headers')
        # Existing intensity and original-file provenance remain authoritative.
        # Missing spatial/grouping fields are added for header-only plane mapping.
        values = {field: value for field, value in current.items() if field not in row}
        for field in ('instance_number', 'frame_index', 'frame_count'):
            if row.get(field) != current[field]:
                values[field] = current[field]
        updates.append((row, values))
    changed = any(values for _, values in updates)
    for row, values in updates:
        row.update(values)
    return changed


def _ordered(frames):
    first = frames[0].header
    orientation = np.asarray(first['orientation_lps']).reshape(2, 3)
    if not np.allclose(orientation @ orientation.T, np.eye(2), atol=1e-4, rtol=0):
        raise StandardizationError('Invalid DICOM orientation vectors')
    normal = np.cross(*orientation)
    for frame in frames:
        row = frame.header
        if (row['rows'], row['columns']) != (first['rows'], first['columns']) or not np.allclose(row['orientation_lps'], first['orientation_lps'], atol=1e-5, rtol=0) or not np.allclose(row['pixel_spacing'], first['pixel_spacing'], atol=1e-5, rtol=0):
            raise StandardizationError('Series contains inconsistent dimensions, orientations or pixel spacing')
    ordered = sorted(frames, key=lambda row: float(np.dot(row.header['position_lps'], normal)))
    positions = np.asarray([row.header['position_lps'] for row in ordered])
    if len(ordered) < 2:
        raise StandardizationError('A single DICOM slice cannot establish volume slice spacing')
    steps = np.diff(positions, axis=0)
    distances = steps @ normal
    if np.any(distances <= 1e-4):
        raise StandardizationError('Duplicate DICOM spatial positions')
    # Siemens PET may encode IPP to 0.01 mm while the real slice increment is
    # 1.64557... mm. The first rounded gap is not the true spacing. Validate all
    # positions against the end-to-end lattice within their decimal precision;
    # cap tolerance at 0.02 mm so coarse integer tags cannot hide missing slices.
    spacing_z = float(np.dot(positions[-1] - positions[0], normal) / (len(ordered)-1))
    resolution = np.max([row.header['position_resolution_mm'] for row in ordered], axis=0)
    tolerance = np.maximum(1e-3, np.minimum(.02, resolution)) + 1e-7
    predicted = positions[0] + np.arange(len(ordered))[:,None] * normal * spacing_z
    if np.any(np.abs(positions-predicted) > tolerance):
        raise StandardizationError('Missing slices or nonuniform DICOM spacing')
    affine = np.eye(4)
    affine[:3, 0] = orientation[0] * first['pixel_spacing'][1]
    affine[:3, 1] = orientation[1] * first['pixel_spacing'][0]
    affine[:3, 2] = normal * spacing_z
    affine[:3, 3] = positions[0]
    return ordered, np.diag([-1., -1., 1., 1.]) @ affine


def _dicom_layout(paths, headers, checkpoint):
    frames, first = [], None
    identities, patients, sop_ids = set(), set(), set()
    for path in paths:
        checkpoint()
        header = headers.get(path)
        if header is None:
            ds = identify_dicom(path)
            if ds is None:
                raise StandardizationError(f'Invalid DICOM file: {path.name}')
            header = describe_dicom_header(path, ds)
        identities.add((header.study_uid, header.series_uid))
        patients.add(header.patient_id)
        if header.sop_uid in sop_ids:
            raise StandardizationError('Duplicate SOPInstanceUID; remove duplicate input references')
        sop_ids.add(header.sop_uid)
        if first is None:
            first = header
        frames.extend(header.frames)
    if len(identities) != 1 or len(patients) != 1 or not frames:
        raise StandardizationError('Input must contain one patient and one Study/Series UID')
    position_keys = [tuple(np.round(frame.header['position_lps'], 5)) for frame in frames]
    grouped = defaultdict(list)
    if len(set(position_keys)) == len(position_keys):
        grouped[()] = frames
    else:
        for frame in frames:
            key = frame.group
            grouped[(key[0], key[1], key[2], '', key[4], key[5])].append(frame)
        # FrameAcquisitionNumber may vary for every spatial frame. Use it only
        # when b-value/time/echo tags do not already separate complete volumes.
        if any(len({tuple(np.round(f.header['position_lps'], 5)) for f in group}) != len(group) for group in grouped.values()):
            grouped.clear()
            for frame in frames:
                grouped[frame.group].append(frame)
        if len(grouped) < 2:
            raise StandardizationError('Repeated positions lack distinct b-value/time/acquisition grouping tags')
    volumes = []
    def group_order(item):
        key = item[0]
        if not key:
            return (-1., (), (0., ''), (0., ''), '', ())
        def tag_order(value):
            try:
                return (float(value), '')
            except (TypeError, ValueError):
                return (0., str(value))
        return (-1. if key[0] is None else key[0], key[1], tag_order(key[2]), tag_order(key[3]), key[4], key[5])
    for key, group in sorted(grouped.items(), key=group_order):
        ordered, affine = _ordered(group)
        if volumes and (len(ordered) != len(volumes[0][0]) or not np.allclose(affine, volumes[0][1], atol=1e-4, rtol=0)):
            raise StandardizationError('DWI/time volumes must share the same spatial grid')
        volumes.append((ordered, affine))
    provenance = {'source_format': 'dicom', 'study_instance_uid': first.study_uid,
        'series_instance_uid': first.series_uid, 'series_description': first.description,
        'modality': first.modality, 'fourth_dimension':
        ('diffusion_volume' if any(f.header['b_value_s_per_mm2'] is not None for f in frames) else 'temporal_volume') if len(volumes)>1 else None}
    return volumes, provenance, first.bits, first.signed


def dicom_layout(paths, *, checkpoint=lambda: None):
    volumes, provenance, _, _ = _dicom_layout([Path(path).resolve() for path in paths], {}, checkpoint)
    return volumes, provenance


def standardize_dicom(paths, destination, *, overwrite=False, intensity_mode='rescaled', checkpoint=lambda: None,
                      headers=None, archived_sources=None):
    """Convert a series without interpolation; stored mode is explicit model-only compatibility."""
    if intensity_mode not in {'rescaled', 'stored'}:
        raise StandardizationError('intensity_mode must be rescaled or stored')
    paths = [Path(path).resolve() for path in paths]
    destination = Path(destination).resolve()
    if destination in paths or any(destination.exists() and destination.samefile(path) for path in paths):
        raise StandardizationError('Destination must not replace a source file')
    source_stats = {path: source_version(path) for path in paths}
    if archived_sources is None:
        fingerprints = None
    else:
        if source_stats.keys() != archived_sources.keys() or any(
                archived_sources[path].version != version for path, version in source_stats.items()):
            raise StandardizationError('DICOM source changed after archival')
        fingerprints = [source.fingerprint()
            for source in sorted(archived_sources.values(), key=lambda item: item.member)]
    volumes, provenance, bits, signed = _dicom_layout(paths, headers or {}, checkpoint)
    if fingerprints is None:
        fingerprints = [{'path': str(path), 'sha256': sha256_file(path, checkpoint)} for path in sorted(paths)]
    first = volumes[0][0][0].header
    shape = (first['columns'], first['rows'], len(volumes[0][0])) + ((len(volumes),) if len(volumes)>1 else ())
    # Integer linear transforms can retain integer precision and compact storage.
    # Fractional scaling stays float64, matching exact per-slice conversion.
    dtype = np.dtype('float64')
    all_frames = [frame for group, _ in volumes for frame in group]
    scales = [(frame.header['slope'], frame.header['intercept']) if intensity_mode == 'rescaled' else (1., 0.) for frame in all_frames]
    if 0 < bits <= 32 and all(float(slope).is_integer() and float(intercept).is_integer() for slope, intercept in scales):
        raw_low, raw_high = (-(2**(bits-1)), 2**(bits-1)-1) if signed else (0, 2**bits-1)
        limits = [value * slope + intercept for slope, intercept in scales for value in (raw_low, raw_high)]
        for candidate in ('uint8','int8','uint16','int16','uint32','int32','int64'):
            info = np.iinfo(candidate)
            if info.min <= min(limits) <= max(limits) <= info.max:
                dtype = np.dtype(candidate); break
    # A disk-backed construction avoids a second full PET volume in RAM.
    with tempfile.TemporaryDirectory(prefix='pds-dicom-standard-') as temporary, ExitStack() as allocations:
        data = np.memmap(Path(temporary)/'voxels.bin', mode='w+', dtype=dtype, shape=shape, order='F')
        # Close the Windows mapping before deleting the directory, including
        # decoder errors or cancellation; preserve the original useful error.
        allocations.callback(data._mmap.close)
        cached_path, pixels, already_scaled = None, None, False
        for vi, (frames, _) in enumerate(volumes):
            for zi, frame in enumerate(frames):
                checkpoint()
                if cached_path != frame.path:
                    ds = pydicom.dcmread(frame.path)
                    try:
                        pixels = ds.pixel_array
                        already_scaled = False
                    except Exception as error:
                        if intensity_mode == 'stored':
                            raise StandardizationError('Stored-pixel conversion needs a compatible pydicom pixel decoder; rescaled fallback is forbidden') from error
                        if int(getattr(ds, 'NumberOfFrames', 1)) != 1:
                            raise StandardizationError('Compressed enhanced DICOM needs a compatible pydicom pixel decoder') from error
                        import SimpleITK as sitk
                        native = Path(temporary)/'decode.dcm'
                        shutil.copyfile(frame.path, native)
                        pixels = sitk.GetArrayFromImage(sitk.ReadImage(str(native)))
                        already_scaled = True
                    cached_path = frame.path
                array = pixels[frame.frame] if pixels.ndim == 3 else pixels
                if array.shape != (first['rows'], first['columns']):
                    raise StandardizationError('Decoded DICOM pixel dimensions do not match the header')
                if intensity_mode == 'rescaled' and not already_scaled:
                    actual = np.array(array, dtype=np.float64, copy=True)
                    actual *= frame.header['slope']
                    actual += frame.header['intercept']
                else:
                    actual = np.asarray(array, dtype=np.float64)
                if not np.isfinite(actual).all():
                    raise StandardizationError('DICOM decoded pixels contain nonfinite values')
                if len(volumes)>1:
                    data[:, :, zi, vi] = actual.T
                else:
                    data[:, :, zi] = actual.T
        image = nib.Nifti1Image(data, volumes[0][1], dtype=data.dtype); image.header.set_xyzt_units('mm')
        image.set_sform(volumes[0][1], 1); image.set_qform(volumes[0][1], 1)
        # Each decoded slice was checked before writing the backing volume.
        canonical, transform = canonicalize_image(image, checkpoint=checkpoint, values_checked=True)
        if any(source_version(path) != previous for path, previous in source_stats.items()):
            raise StandardizationError('DICOM source changed during conversion')
        _atomic_image(canonical, destination, overwrite=overwrite, checkpoint=checkpoint)
        del canonical, image
        del data
    frames_metadata = [[frame.header if archived_sources is None else
                        {**frame.header, 'filename': archived_sources[frame.path].member}
                        for frame in frames] for frames, _ in volumes]
    frame_ids = {row['frame_of_reference_uid'] for group in frames_metadata for row in group}
    reference = next(iter(frame_ids)) if len(frame_ids) == 1 else ''
    source_provenance = {'source_files': fingerprints}
    if all('sha256' in item for item in fingerprints):
        source_provenance['source_sha256'] = hashlib.sha256(json.dumps(fingerprints, sort_keys=True).encode()).hexdigest()
    return {**transform, **provenance, **source_provenance,
        'output_sha256': sha256_file(destination, checkpoint), 'output_name': destination.name,
        'source_slices': frames_metadata[0] if len(volumes)==1 else [row for group in frames_metadata for row in group],
        'volumes': [{'index':i, 'b_value_s_per_mm2': group[0]['b_value_s_per_mm2'],
            'gradient_orientation_lps':group[0]['gradient_orientation_lps'],
            'acquisition_number':group[0]['acquisition_number'], 'echo_number':group[0]['echo_number'],
            'image_type':group[0]['image_type'],
            'temporal_position':group[0]['temporal_position'], 'slice_count':len(group)} for i,group in enumerate(frames_metadata)],
        'reference_id': f'dicom:{reference}' if reference else '', 'frame_of_reference_uid': reference,
        'dicom_intensity': {'stored_space':'stored_pixels', 'converted_space':'rescaled' if intensity_mode == 'rescaled' else 'stored_pixels',
            'intensity_mode':intensity_mode,
            'units':sorted({row['units'] for group in frames_metadata for row in group}),
            'per_slice_rescale':intensity_mode == 'rescaled', 'rescale_applied_once':intensity_mode == 'rescaled', 'suv_converted':False}}
