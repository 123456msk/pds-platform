"""原始序列归档、NIfTI 派生文件与检查清单。路径全部相对于存储卷。"""
import hashlib
import json
import os
import shutil
import tempfile
import zipfile
from contextlib import nullcontext
from math import prod
from pathlib import Path
from uuid import uuid4

from sqlalchemy import select

from app.core import storage
from app.models import Examination
from app.models import ImagingFile
from app.models import ImagingSeries
from app.models import ImagingStudy
from app.models import Patient
from app.modules.imaging import parsing as imaging
from .standardizer.dicom import ArchivedSource, source_version


_NIFTI_INTENSITY_SPACES = {"MRI": "mr_signal", "CT": "ct_hu", "PET": "pet_bqml"}


def _default_nifti_intensity(modality: str) -> dict:
    return {"space": _NIFTI_INTENSITY_SPACES.get(modality, "unknown"), "source": "modality_default"}


def prepare_layout(exam: Examination, volume_id="v01") -> Path:
    root = storage.exam_dir(volume_id, exam.patient_id, exam.id, exam.exam_date)
    for name in ("original", "nifti"):
        (root / name).mkdir(parents=True, exist_ok=True)
    return root


def series_name(series: ImagingSeries) -> str:
    kind = series.series_type.lower()
    if kind in {"other", "mri"}:
        kind = f"{series.modality.lower()}_other"
    return f"{kind}_{series.id:03d}"


def original_directory(series: ImagingSeries, exam: Examination) -> Path:
    root = prepare_layout(exam, series.volume_id)
    return root / "original" / ("mri" if series.modality == "MRI" else series.modality.lower())


def _native_temp():
    # SimpleITK 的 Windows 原生 I/O 在中文路径下可能失败。
    directory = tempfile.TemporaryDirectory(prefix="pds-native-", dir=os.getenv("PDS_NATIVE_TEMP") or None)
    if not str(directory.name).isascii():
        directory.cleanup()
        raise imaging.ParseError("影像转换暂存路径需为英文，请将 PDS_NATIVE_TEMP 配置到可写的英文目录")
    return directory


def model_input_metadata_path(path: Path) -> Path:
    return path.with_name(path.name.removesuffix(".gz").removesuffix(".nii") + ".json")


def model_input_metadata(series: ImagingSeries) -> dict:
    if not series.nifti_path:
        return {}
    image = storage.absolute_path(series.volume_id, series.nifti_path)
    path = model_input_metadata_path(image)
    metadata = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    if series.file_format == "nifti":
        intensity = metadata.get("intensity") or {}
        space = intensity.get("space")
        # Resolve defaults against the active modality, including older sidecars
        # and cases reclassified after import. Preserve explicit unit settings.
        if space in (None, "", "unknown", "mr_signal") or intensity.get("source") == "modality_default":
            metadata["intensity"] = _default_nifti_intensity(series.modality)
    if series.file_format == 'dicom' and not metadata.get('source_slices'):
        from .dicom_metadata import from_archive
        archive = storage.absolute_path(series.volume_id, series.relative_path)
        if archive.is_file():
            metadata = {**from_archive(archive), **metadata}
    from .spatial import describe_path
    metadata['geometry'] = describe_path(image, metadata.get('reference_id', ''))
    metadata['geometry']['frame_of_reference_uid'] = metadata.get('frame_of_reference_uid', '')
    return metadata


def public_metadata(metadata: dict) -> dict:
    # Per-slice quantitative provenance belongs in immutable task snapshots,
    # not in every status poll or series picker response.
    return {key: metadata[key] for key in ('schema_version', 'source_format', 'geometry', 'shape',
        'intensity', 'dicom_intensity', 'volumes', 'fourth_dimension') if key in metadata}


def store_dicom(db, series: ImagingSeries, exam: Examination, records, created_paths: list[Path], *, timing=None):
    archive_path = original_directory(series, exam) / f"{series_name(series)}.zip"
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    relative = storage.relative_path(series.volume_id, archive_path)
    archived_sources: dict[Path, ArchivedSource] = {}
    hash_originals = series.modality not in {"PET", "CT"}
    with timing.measure("dicom_archive") if timing is not None else nullcontext():
        # PET/CT uses the ZIP member CRC; other modalities retain per-file SHA-256.
        with zipfile.ZipFile(archive_path, "x", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
            created_paths.append(archive_path)
            for index, record in enumerate(records, 1):
                path = record.source_path.resolve()
                version = source_version(path)
                if record.header_version is not None and record.header_version != version:
                    raise imaging.ParseError("归档前 DICOM 源文件发生变化")
                member = f"{index:06d}.dcm"
                info = zipfile.ZipInfo.from_file(path, member)
                digest = hashlib.sha256() if hash_originals else None
                with path.open("rb") as source, archive.open(info, "w") as target:
                    while chunk := source.read(1024 * 1024):
                        target.write(chunk)
                        if digest is not None:
                            digest.update(chunk)
                if source_version(path) != version:
                    raise imaging.ParseError("归档期间 DICOM 源文件发生变化")
                archived = ArchivedSource(member, digest.hexdigest() if digest is not None else "",
                                          version, crc32=info.CRC)
                archived_sources[path] = archived
                db.add(ImagingFile(
                    series_id=series.id, study_id=series.study_id, filename=record.filename,
                    file_size=version[0], file_hash=archived.sha256, file_format="dicom",
                    volume_id=series.volume_id, relative_path=relative,
                    archive_member=member, instance_number=record.instance_number, sop_instance_uid=record.sop_uid,
                ))
    series.relative_path = relative
    with timing.measure("dicom_conversion") if timing is not None else nullcontext():
        convert_dicom_input(series, exam, records, created_paths, archived_sources=archived_sources)


def _verify_generated_nifti(path: Path, metadata: dict) -> None:
    """Check the canonical writer's single gzip member without decoding the volume twice."""
    import nibabel as nib

    image = nib.load(path)
    geometry = metadata['geometry']
    dtype = image.get_data_dtype()
    if (not geometry['spatial_verified'] or geometry['canonical_orientation'] != 'LPI'
            or list(image.shape) != metadata['shape'] or dtype.kind not in 'iuf'):
        raise imaging.ParseError('生成的 NIfTI 尺寸、方向或体素格式不正确')
    length = int(image.dataobj.offset) + prod(image.shape) * dtype.itemsize
    if length > storage.MAX_ARCHIVE_UNCOMPRESSED_BYTES:
        raise imaging.ParseError('生成的 NIfTI 解压后大小超过上限')
    # The writer closes and hashes the gzip before handing it over. ISIZE
    # records the size modulo 2**32, including the NIfTI header and extensions.
    with path.open('rb') as compressed:
        compressed.seek(-4, os.SEEK_END)
        if int.from_bytes(compressed.read(4), 'little') != length % (2**32):
            raise imaging.ParseError('生成的 NIfTI 体素大小不完整')


def convert_dicom_input(series: ImagingSeries, exam: Examination, records, created_paths: list[Path], *,
                        archived_sources: dict[Path, ArchivedSource] | None = None):
    root = prepare_layout(exam, series.volume_id)
    target = root / "nifti" / f"{series_name(series)}_lpi_v3.nii.gz"
    metadata_target = model_input_metadata_path(target)
    first_created = len(created_paths)
    try:
        if target.exists() or metadata_target.exists():
            raise imaging.ParseError("模型输入文件已存在，未覆盖")
        paths = [record.source_path.resolve() for record in records]
        headers = {path: record.conversion_header for path, record in zip(paths, records)
                   if record.conversion_header is not None and record.header_version == source_version(path)}
        # Pydicom/nibabel accept the original paths. Stage the derived volume
        # on its final filesystem so publishing does not copy a full NIfTI.
        with tempfile.TemporaryDirectory(prefix=".dicom-", dir=target.parent) as directory:
            output = Path(directory) / target.name
            metadata = imaging.convert_to_nifti(paths, output, headers=headers, archived_sources=archived_sources,
                                                overwrite=True)
            _verify_generated_nifti(output, metadata)
            if os.name == "nt":
                output.rename(target)  # Windows rename does not replace an existing file.
            else:
                os.link(output, target)
            created_paths.append(target)
            originals = {record.sop_uid: record.filename for record in records}
            for row in metadata.get('source_slices', []):
                row['original_filename'] = originals.get(row['sop_instance_uid'], row['filename'])
            with metadata_target.open("x", encoding="utf-8") as handle:
                created_paths.append(metadata_target)
                json.dump(metadata, handle, ensure_ascii=False, indent=2)
        series.nifti_path = storage.relative_path(series.volume_id, target)
        series.conversion_status, series.conversion_error = "ready", ""
    except Exception as error:
        # 原始归档仍然落库，转换失败可重试，不丢弃原始影像。
        series.nifti_path = ""
        series.conversion_status = "failed"
        series.conversion_error = f"NIfTI 转换失败：{error}"[:480]
        for path in created_paths[first_created:]:
            path.unlink(missing_ok=True)


def retry_dicom_input(db, series: ImagingSeries, exam: Examination, created_paths: list[Path]):
    """Rebuild derived files from the preserved archive; never rewrite originals."""
    if series.file_format != "dicom" or series.conversion_status == "ready":
        raise imaging.ParseError("仅支持重新转换未就绪的 DICOM 序列")
    archive = storage.absolute_path(series.volume_id, series.relative_path)
    if not archive.is_file() or not zipfile.is_zipfile(archive):
        raise imaging.ParseError("原始 DICOM 归档不存在或格式不正确")
    with _native_temp() as directory:
        records = imaging.extract_dicom_zip(archive, Path(directory), prepare_conversion=True)
        if len(records) != series.slice_count:
            raise imaging.ParseError("原始归档的有效切片数量与记录不一致，未转换")
        convert_dicom_input(series, exam, records, created_paths)


def store_nifti(db, series: ImagingSeries, exam: Examination, source: Path, created_paths: list[Path], *, timing=None):
    root = prepare_layout(exam, series.volume_id)
    original = root / "original" / "nifti" / f"{series.id:03d}" / source.name
    original.parent.mkdir(parents=True, exist_ok=True)
    with timing.measure("nifti_archive") if timing is not None else nullcontext():
        with original.open("xb") as out, source.open("rb") as handle:
            created_paths.append(original)
            shutil.copyfileobj(handle, out)
        series.relative_path = storage.relative_path(series.volume_id, original)
        file_record = ImagingFile(
            series_id=series.id, study_id=series.study_id, filename=source.name,
            file_size=original.stat().st_size, file_format="nifti",
            volume_id=series.volume_id, relative_path=series.relative_path,
        )
        db.add(file_record)
    target = root / "nifti" / f"{series_name(series)}_lpi_v3.nii.gz"
    with timing.measure("nifti_conversion") if timing is not None else nullcontext():
        try:
            if target.exists():
                raise imaging.ParseError("模型输入文件已存在，未覆盖")
            from .standardization import standardize
            with tempfile.TemporaryDirectory(prefix=".nifti-", dir=target.parent) as directory:
                output = Path(directory) / target.name
                metadata = standardize(original, output, {'source_format': 'nifti',
                    'intensity': _default_nifti_intensity(series.modality)})
                file_record.file_hash = metadata['standardization']['source_sha256']
                metadata['original_file_sha256'] = file_record.file_hash
                _verify_generated_nifti(output, metadata)
                if os.name == "nt":
                    output.rename(target)
                else:
                    os.link(output, target)
                created_paths.append(target)
            metadata_target = model_input_metadata_path(target)
            with metadata_target.open('x', encoding='utf-8') as handle:
                created_paths.append(metadata_target)
                json.dump(metadata, handle, ensure_ascii=False, indent=2)
            series.nifti_path = storage.relative_path(series.volume_id, target)
            series.conversion_status, series.conversion_error = "ready", ""
        except Exception as error:
            if not file_record.file_hash:
                file_record.file_hash = imaging.sha256_file(original)
            series.nifti_path, series.conversion_status = "", "failed"
            series.conversion_error = f"NIfTI 准备失败：{error}"[:480]
            if target in created_paths:
                target.unlink(missing_ok=True)
            sidecar = model_input_metadata_path(target)
            if sidecar in created_paths:
                sidecar.unlink(missing_ok=True)


def write_manifest(db, exam: Examination):
    # 在检查行锁下刷新，避免同时导入和删除把清单写成旧状态。
    db.execute(select(Examination.id).where(Examination.id == exam.id).with_for_update())
    patient = db.get(Patient, exam.patient_id)
    rows = db.scalars(select(ImagingSeries).join(ImagingStudy).where(ImagingStudy.examination_id == exam.id).order_by(ImagingSeries.id)).all()
    root = prepare_layout(exam)
    target = root / "manifest.json"
    existing = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {}
    existing.update({
        "schema_version": 2, "patient_id": exam.patient_id,
        "patient_number": patient.patient_number if patient else "",
        "examination_id": exam.id, "exam_number": exam.exam_number,
        "exam_date": exam.exam_date.isoformat(),
        "series": [{
            "id": s.id, "study_uid": s.study.study_uid, "series_uid": s.series_uid,
            "modality": s.modality, "series_type": s.series_type,
            "description": s.series_description, "source_format": s.file_format,
            "slice_count": s.slice_count, "review_status": s.review_status,
            "volume_id": s.volume_id, "original": s.relative_path,
            "model_input": s.nifti_path, "conversion_status": s.conversion_status,
            "conversion_error": s.conversion_error,
            "model_input_metadata": model_input_metadata(s),
        } for s in rows],
    })
    temporary = target.with_name(f".manifest-{uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def remove_artifact(path: Path):
    if path.is_dir():
        storage.remove_tree(path)
    else:
        path.unlink(missing_ok=True)


def rename_assets(db, series: ImagingSeries, exam: Examination):
    """人工确认分类后同步可读文件名；旧版目录仍保持兼容。"""
    source = storage.absolute_path(series.volume_id, series.relative_path)
    if not source.is_file():
        return  # 旧版散装目录
    moves = []
    if series.file_format == "dicom":
        dest = original_directory(series, exam) / f"{series_name(series)}.zip"
        moves.append((source, dest, "relative_path"))
    if series.nifti_path:
        original = storage.absolute_path(series.volume_id, series.nifti_path)
        suffix = '_lpi_v3' if model_input_metadata(series).get('spatial_contract') == 'canonical-lpi-mm-v3' else ''
        dest = prepare_layout(exam, series.volume_id) / "nifti" / f"{series_name(series)}{suffix}.nii.gz"
        moves.append((original, dest, "nifti_path"))
        if model_input_metadata_path(original).is_file():
            moves.append((model_input_metadata_path(original), model_input_metadata_path(dest), None))
    for original, dest, _ in moves:
        if original != dest and dest.exists():
            raise storage.StorageError("目标影像文件已存在，未覆盖")
    completed = []
    try:
        for original, dest, field in moves:
            if original == dest:
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            original.rename(dest)
            completed.append((original, dest))
            if field:
                setattr(series, field, storage.relative_path(series.volume_id, dest))
            if field == "relative_path":
                for file in db.scalars(select(ImagingFile).where(ImagingFile.series_id == series.id)):
                    file.relative_path = series.relative_path
        db.commit()
    except Exception:
        db.rollback()
        for original, dest in reversed(completed):
            dest.rename(original)
        raise
