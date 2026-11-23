"""医学影像解析服务。

整合第一版 dicom_processing.py 的成熟实现（pydicom + SimpleITK），
并扩展 NIfTI 解析、MRI/CT/PET 序列自动分类，对接存储卷机制。

职责：
- DICOM 元数据读取与 Study/Series 组织
- 空间位置排序（不按文件名排序）
- MRI 序列自动分类（T2WI / DWI / ADC / 其他）
- CT / PET 区分（依据 Modality，不因目录名误判）
- NIfTI 维度、体素间距、仿射矩阵、方向解析
- 异常标记（缺关键信息、混合患者、重复）
"""

import hashlib
import gzip
import math
import re
import shutil
import zipfile
from collections import defaultdict
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path
from pathlib import PurePosixPath
from typing import Callable

import nibabel as nib
import numpy as np
import pydicom
from SimpleITK import ImageSeriesReader_GetGDCMSeriesFileNames

from app.core.config import MAX_ARCHIVE_COMPRESSION_RATIO
from app.core.config import MAX_ARCHIVE_MEMBERS
from app.core.config import MAX_ARCHIVE_UNCOMPRESSED_BYTES
from .standardizer.dicom import DicomHeader, ArchivedSource, describe_dicom_header, source_version

DICOM_SUFFIXES = {".dcm", ".ima"}
NIFTI_SUFFIXES = {".nii", ".nii.gz", ".gz"}
LEADING_INDEX_PATTERN = re.compile(r"^(\d+)")

# 需要读取的关键 DICOM 标签
KEY_TAGS = [
    "PatientID",
    "PatientName",
    "StudyInstanceUID",
    "SeriesInstanceUID",
    "SOPInstanceUID",
    "Modality",
    "StudyDate",
    "SeriesDescription",
    "ProtocolName",
    "ImagePositionPatient",
    "ImageOrientationPatient",
    "PixelSpacing",
    "SliceThickness",
    "ImageType",
    "InstanceNumber",
    "Rows",
    "Columns",
]


class ParseError(RuntimeError):
    """解析失败，携带用户可读信息。"""


@dataclass
class DicomRecord:
    source_path: Path
    filename: str
    series_uid: str
    sop_uid: str
    series_description: str
    protocol_name: str
    modality: str
    study_uid: str
    study_date: str
    instance_number: int
    position: tuple[float, float, float] | None = None
    orientation: tuple[float, float, float, float, float, float] | None = None
    pixel_spacing: tuple[float, float] | None = None
    slice_thickness: float | None = None
    rows: int = 0
    columns: int = 0
    image_type: tuple = field(default_factory=tuple)
    patient_id: str = ""
    patient_name: str = ""
    diffusion_b_value: float | None = None
    diffusion_gradient: tuple[float, float, float] | None = None
    diffusion_source: str = ""
    temporal_position: str = ""
    acquisition_number: str = ""
    echo_number: str = ""
    conversion_header: DicomHeader | None = field(default=None, repr=False, compare=False)
    header_version: tuple[int, int, int, int, int] | None = field(default=None, repr=False, compare=False)


@dataclass
class ParsedSeries:
    """一个解析完成的序列。"""
    series_uid: str
    modality: str
    series_type: str  # T2WI / DWI / ADC / CT / PET / other
    series_description: str
    protocol_name: str
    study_uid: str
    study_date: str
    study_description: str
    source: str  # dicom / nifti
    file_format: str
    slice_count: int
    width: int
    height: int
    pixel_spacing: str
    slice_thickness: str
    position: list
    orientation: list
    files: list[DicomRecord] = field(default_factory=list)
    ordered_files: list[Path] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    nifti_affine: list = field(default_factory=list)
    nifti_shape: list = field(default_factory=list)


def sha256_file(path: Path, chunk: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            data = handle.read(chunk)
            if not data:
                break
            digest.update(data)
    return digest.hexdigest()


def _safe_archive_path(name: str) -> PurePosixPath:
    path = PurePosixPath(name.replace("\\", "/"))
    if path.is_absolute() or ".." in path.parts:
        raise ParseError(f"ZIP 包含不安全路径：{name}")
    return path


def _looks_like_dicom(name: str) -> bool:
    stem = PurePosixPath(name).name
    return PurePosixPath(stem).suffix.lower() in DICOM_SUFFIXES or bool(re.fullmatch(r"\d+_\d+", stem))


def _looks_like_nifti(name: str) -> bool:
    lowered = PurePosixPath(name).name.lower()
    return lowered.endswith(".nii") or lowered.endswith(".nii.gz")


def _validate_archive(members: list[zipfile.ZipInfo]) -> None:
    files = [m for m in members if not m.is_dir()]
    if len(files) > MAX_ARCHIVE_MEMBERS:
        raise ParseError(f"ZIP 文件数量超过上限 {MAX_ARCHIVE_MEMBERS}。")
    total = sum(m.file_size for m in files)
    if total > MAX_ARCHIVE_UNCOMPRESSED_BYTES:
        raise ParseError(f"ZIP 解压后总大小超过上限（{MAX_ARCHIVE_UNCOMPRESSED_BYTES / 1024**3:g} GiB）。")
    for member in files:
        _safe_archive_path(member.filename)
        if member.flag_bits & 0x1:
            raise ParseError("不支持加密 ZIP 文件。")
        if member.file_size <= 0:
            continue
        ratio = member.file_size / max(member.compress_size, 1)
        if ratio > MAX_ARCHIVE_COMPRESSION_RATIO:
            raise ParseError(f"ZIP 条目压缩比异常：{member.filename}")


def _read_dicom_record(path: Path, *, prepare_conversion: bool = False) -> DicomRecord | None:
    """读取单个 DICOM 文件的元数据。失败返回 None（交给调用方标记异常）。"""
    try:
        version = source_version(path) if prepare_conversion else None
        ds = pydicom.dcmread(str(path), stop_before_pixels=True, force=True)
    except Exception:
        return None
    position = getattr(ds, "ImagePositionPatient", None)
    orientation = getattr(ds, "ImageOrientationPatient", None)
    spacing = getattr(ds, "PixelSpacing", None)
    # force=True 也会把空文件或普通文本读成 Dataset，必须再验证关键标签。
    for tag in ("StudyInstanceUID", "SeriesInstanceUID", "SOPInstanceUID"):
        uid = str(getattr(ds, tag, ""))
        if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", uid) or len(uid) > 64:
            return None
    try:
        record = _dicom_record(path, ds, position, orientation, spacing)
    except (ValueError, TypeError, OverflowError):
        return None
    if prepare_conversion:
        try:
            record.conversion_header = describe_dicom_header(path.resolve(), ds)
        except (ValueError, TypeError, OverflowError, AttributeError):
            # Archive still succeeds if strict geometry parsing later fails.
            pass
        if source_version(path) != version:
            raise ParseError("读取期间 DICOM 源文件发生变化")
        record.header_version = version
    return record


def _diffusion_metadata(ds):
    # DICOM MR Diffusion Macro; legacy Siemens single-frame images use a
    # private block. Resolve its creator rather than assuming block 0x10.
    diffusion = ds.MRDiffusionSequence[0] if getattr(ds, "MRDiffusionSequence", None) else ds
    b_value = getattr(diffusion, "DiffusionBValue", None)
    gradient_ds = diffusion.DiffusionGradientDirectionSequence[0] if getattr(diffusion, "DiffusionGradientDirectionSequence", None) else diffusion
    gradient = getattr(gradient_ds, "DiffusionGradientOrientation", None)
    source = "DICOM MR Diffusion" if b_value is not None else ""
    if b_value is None and str(getattr(ds, "Manufacturer", "")).upper().startswith("SIEMENS"):
        try:
            block = ds.private_block(0x0019, "SIEMENS MR HEADER", create=False)
            element = ds.get(block.get_tag(0x0C))
            if element is not None:
                b_value = element.value
                element = ds.get(block.get_tag(0x0E))
                gradient = element.value if element is not None else None
                source = "SIEMENS MR HEADER"
        except KeyError:
            pass
    if b_value is None:
        return None, None, ""
    b_value = float(b_value)
    if not math.isfinite(b_value) or b_value < 0:
        raise ValueError("Invalid diffusion b-value")
    vector = tuple(float(v) for v in gradient) if gradient is not None else None
    if vector is not None and (len(vector) != 3 or not all(math.isfinite(v) for v in vector)):
        raise ValueError("Invalid diffusion gradient")
    return b_value, vector, source


def _dicom_record(path, ds, position, orientation, spacing) -> DicomRecord:
    b_value, gradient, diffusion_source = _diffusion_metadata(ds)
    return DicomRecord(
        source_path=path,
        filename=path.name,
        series_uid=str(getattr(ds, "SeriesInstanceUID", "") or "unknown"),
        sop_uid=str(getattr(ds, "SOPInstanceUID", "") or ""),
        series_description=str(getattr(ds, "SeriesDescription", "") or ""),
        protocol_name=str(getattr(ds, "ProtocolName", "") or ""),
        modality=str(getattr(ds, "Modality", "") or "").upper(),
        study_uid=str(getattr(ds, "StudyInstanceUID", "") or "unknown"),
        study_date=str(getattr(ds, "StudyDate", "") or ""),
        instance_number=int(getattr(ds, "InstanceNumber", 0) or 0),
        position=tuple(float(v) for v in position) if position is not None and len(position) == 3 else None,
        orientation=tuple(float(v) for v in orientation) if orientation is not None and len(orientation) == 6 else None,
        pixel_spacing=tuple(float(v) for v in spacing) if spacing is not None and len(spacing) == 2 else None,
        slice_thickness=float(getattr(ds, "SliceThickness", 0) or 0) or None,
        rows=int(getattr(ds, "Rows", 0) or 0),
        columns=int(getattr(ds, "Columns", 0) or 0),
        image_type=tuple(str(v) for v in (getattr(ds, "ImageType", None) or [])),
        patient_id=str(getattr(ds, "PatientID", "") or ""),
        patient_name=str(getattr(ds, "PatientName", "") or ""),
        diffusion_b_value=b_value, diffusion_gradient=gradient, diffusion_source=diffusion_source,
        temporal_position=str(getattr(ds, "TemporalPositionIdentifier", "") or ""),
        acquisition_number=str(getattr(ds, "AcquisitionNumber", "") or ""),
        echo_number=str(getattr(ds, "EchoNumbers", "") or ""),
    )


def extract_dicom_zip(zip_path: Path, destination: Path, *, prepare_conversion: bool = False) -> list[DicomRecord]:
    """解压 ZIP 并读取其中的 DICOM 文件（含安全校验）。"""
    destination.mkdir(parents=True, exist_ok=True)
    records: list[DicomRecord] = []
    with zipfile.ZipFile(zip_path) as archive:
        members = archive.infolist()
        _validate_archive(members)
        for member in members:
            if member.is_dir() or member.filename.startswith("__MACOSX"):
                continue
            name = _safe_archive_path(member.filename)
            if _looks_like_nifti(str(name)):
                continue
            extracted = destination / f"{len(records):06d}_{name.name}"
            with archive.open(member) as source, extracted.open("wb") as target:
                shutil.copyfileobj(source, target)
            record = _read_dicom_record(extracted, prepare_conversion=prepare_conversion)
            if record is None:
                extracted.unlink(missing_ok=True)
                continue
            records.append(record)
    if not records:
        raise ParseError(f"{zip_path.name} 中没有找到可解析的 DICOM 文件。")
    return records


def extract_nifti_zip(zip_path: Path, destination: Path) -> list[Path]:
    """解压 ZIP 并返回其中的 NIfTI 文件路径。"""
    destination.mkdir(parents=True, exist_ok=True)
    outputs: list[Path] = []
    with zipfile.ZipFile(zip_path) as archive:
        _validate_archive(archive.infolist())
        for member in archive.infolist():
            if member.is_dir() or member.filename.startswith("__MACOSX"):
                continue
            name = _safe_archive_path(member.filename)
            if not _looks_like_nifti(str(name)):
                continue
            extracted = destination / f"{len(outputs):06d}_{name.name}"
            with archive.open(member) as source, extracted.open("wb") as target:
                shutil.copyfileobj(source, target)
            outputs.append(extracted)
    if not outputs:
        raise ParseError(f"{zip_path.name} 中没有找到 NIfTI 文件。")
    return outputs


def _cross(left, right):
    return (
        left[1] * right[2] - left[2] * right[1],
        left[2] * right[0] - left[0] * right[2],
        left[0] * right[1] - left[1] * right[0],
    )


def _dot(left, right):
    return sum(a * b for a, b in zip(left, right))


def sort_records(records: list[DicomRecord]) -> list[DicomRecord]:
    """按空间位置排序切片，缺失空间信息时回退到 InstanceNumber。"""
    reference = next((r for r in records if r.position is not None and r.orientation is not None), None)
    if reference:
        normal = _cross(reference.orientation[:3], reference.orientation[3:])
        return sorted(
            records,
            key=lambda r: (
                _dot(r.position, normal) if r.position is not None else float(r.instance_number),
                r.instance_number,
            ),
        )
    return sorted(records, key=lambda r: r.instance_number)


def _series_text(record: DicomRecord) -> str:
    return " ".join(
        str(getattr(record, field, "") or "")
        for field in ("series_description", "protocol_name")
    ).lower() + " " + " ".join(record.image_type).lower()


def classify_mri(record: DicomRecord) -> str:
    """MRI 序列自动分类：T2WI / DWI / ADC / 其他。"""
    if record.modality != "MR":
        return "other"
    text = _series_text(record)
    lowered = text
    # ADC 图（扩散系数图）
    if "adc" in lowered or "apparent diffusion" in lowered:
        return "ADC"
    # DWI（扩散加权）
    if "dwi" in lowered or "diffusion" in lowered or "b-value" in lowered or any("B=" in t.upper() for t in record.image_type):
        return "DWI"
    # T2WI（含 TSE/FSE 自旋回波）
    if "t2" in lowered or "tse" in lowered or "fse" in lowered:
        return "T2WI"
    return "other"


def classify_modality(record: DicomRecord) -> str:
    """根据 Modality 归类到平台模态：MRI / CT / PET / other。"""
    modality = record.modality
    if modality == "MR":
        return "MRI"
    if modality == "CT":
        return "CT"
    if modality in {"PT", "PET"}:
        return "PET"
    return "other"


def group_series(records: list[DicomRecord]) -> dict[str, list[DicomRecord]]:
    """按 (StudyUID, SeriesUID) 组织记录。"""
    groups: dict[str, list[DicomRecord]] = defaultdict(list)
    for record in records:
        key = f"{record.study_uid}::{record.series_uid}"
        groups[key].append(record)
    return groups


def parse_dicom_series(records: list[DicomRecord]) -> list[ParsedSeries]:
    """把一组 DICOM 记录按 Study/Series 组织，产出多个 ParsedSeries。"""
    result: list[ParsedSeries] = []
    for group in group_series(records).values():
        ordered = sort_records(group)
        first = ordered[0]
        modality = classify_modality(first)
        series_type = classify_mri(first) if modality == "MRI" else modality
        warnings: list[str] = []
        if first.series_uid == "unknown":
            warnings.append("缺少 SeriesInstanceUID")
        if not any(r.position is not None for r in ordered):
            warnings.append("缺少空间位置信息，切片顺序按 InstanceNumber 排列")
        if len({r.patient_id for r in ordered if r.patient_id}) > 1:
            warnings.append("序列内混合了多个 PatientID，需人工核对")
        spacing = first.pixel_spacing
        result.append(
            ParsedSeries(
                series_uid=first.series_uid,
                modality=modality,
                series_type=series_type,
                series_description=first.series_description,
                protocol_name=first.protocol_name,
                study_uid=first.study_uid,
                study_date=first.study_date,
                study_description=first.series_description,
                source="dicom",
                file_format="dicom",
                slice_count=len(ordered),
                width=first.columns,
                height=first.rows,
                pixel_spacing="\\".join(f"{v}" for v in spacing) if spacing else "",
                slice_thickness=f"{first.slice_thickness}" if first.slice_thickness else "",
                position=list(ordered[0].position) if ordered[0].position else [],
                orientation=list(ordered[0].orientation) if ordered[0].orientation else [],
                files=ordered,
                ordered_files=[r.source_path for r in ordered],
                warnings=warnings,
            )
        )
    return result


def classify_nifti_name(name: str, fallback_modality: str) -> tuple[str, str]:
    """文件名只提供分类建议；含多个模态或无明确标记时留待人工核查。"""
    text = re.sub(r"\.nii(?:\.gz)?$", "", Path(name).name, flags=re.I).lower()
    tokens = set(re.split(r"[^a-z0-9]+", text))
    mri = "ADC" if "adc" in tokens else "DWI" if tokens & {"dwi", "diff", "diffusion"} else "T2WI" if tokens & {"t2", "t2w", "t2wi"} else None
    kinds = ([mri] if mri else []) + (["CT"] if "ct" in tokens else []) + (["PET"] if tokens & {"pet", "pt"} else [])
    if len(kinds) != 1:
        return fallback_modality, "other"
    kind = kinds[0]
    return ("MRI" if kind in {"T2WI", "DWI", "ADC"} else kind), kind


def _validate_nifti_payload(path: Path, image) -> None:
    """逐块读取校验体素数据及 gzip 尾部，不把整个 4D 影像放入内存。"""
    dtype = image.get_data_dtype()
    if dtype.kind not in "iuf":
        raise ValueError("仅支持实数灰度 NIfTI，暂不支持彩色或复数影像")
    expected = int(image.dataobj.offset) + math.prod(image.shape) * dtype.itemsize
    if expected > MAX_ARCHIVE_UNCOMPRESSED_BYTES:
        raise ValueError("NIfTI 解压后大小超过上限")
    if path.name.lower().endswith('.gz'):
        size = 0
        with gzip.open(path, 'rb') as stream:
            while chunk := stream.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_ARCHIVE_UNCOMPRESSED_BYTES:
                    raise ValueError("NIfTI 解压后大小超过上限")
    else:
        size = path.stat().st_size
    if size < expected:
        raise ValueError("体素数据不完整，文件可能被截断，请重新导出或上传")


def parse_nifti(path: Path, suggested_modality: str, suggested_series_type: str) -> ParsedSeries:
    """解析单个 NIfTI 文件，读取维度、间距、仿射矩阵、方向。"""
    try:
        image = nib.load(str(path))
        affine = np.asarray(image.affine).tolist()
        shape = list(image.shape)
        zooms = [float(z) for z in image.header.get_zooms()[:3]]
        # 判断 sform / qform
        _, sform_code = image.header.get_sform(coded=True)
        _, qform_code = image.header.get_qform(coded=True)
        if len(shape) not in (2, 3, 4) or any(size <= 0 for size in shape):
            raise ValueError("仅支持非空的 2D、3D 或 4D NIfTI 影像")
        if not np.isfinite(image.affine).all() or abs(np.linalg.det(image.affine[:3, :3])) < 1e-12:
            raise ValueError("空间矩阵无效")
        if not all(math.isfinite(z) and z > 0 for z in zooms):
            raise ValueError("体素间距无效")
        _validate_nifti_payload(path, image)
    except Exception as error:
        raise ParseError(f"NIfTI 文件无法读取：{error}") from error

    modality = suggested_modality if suggested_modality else "MRI"
    return ParsedSeries(
        series_uid="",
        modality=modality,
        series_type=suggested_series_type if suggested_series_type else "other",
        series_description=path.name,
        protocol_name="",
        study_uid="",
        study_date="",
        study_description=path.name,
        source="nifti",
        file_format="nifti",
        slice_count=int(shape[2]) if len(shape) >= 3 else 1,
        width=int(shape[0]) if shape else 0,
        height=int(shape[1]) if len(shape) >= 2 else 0,
        pixel_spacing="\\".join(f"{z}" for z in zooms[:2]),
        slice_thickness=f"{zooms[2]}" if len(zooms) >= 3 else "",
        position=[],
        orientation=[],
        nifti_affine=affine,
        nifti_shape=shape,
        warnings=[] if int(sform_code) or int(qform_code) else ["NIfTI 缺少 sform 和 qform 空间信息，请核对方向"],
    )


def spatially_ordered_paths(directory: Path) -> list[Path]:
    """用 SimpleITK 的 GDCM 序列读取器返回按空间排序的文件路径。"""
    return [Path(p) for p in ImageSeriesReader_GetGDCMSeriesFileNames(str(directory))]


def convert_to_nifti(dicom_paths: list[Path], output_path: Path, *, headers: dict[Path, DicomHeader] | None = None,
                     archived_sources: dict[Path, ArchivedSource] | None = None, overwrite: bool = False) -> dict:
    """Shared standalone conversion: physical sorting, scaling once, LPI/mm output."""
    from .standardizer import StandardizationError
    from .standardization import standardize_dicom
    try:
        return standardize_dicom(dicom_paths, output_path, headers=headers, archived_sources=archived_sources,
                                 overwrite=overwrite)
    except StandardizationError as error:
        raise ParseError(str(error)) from error
