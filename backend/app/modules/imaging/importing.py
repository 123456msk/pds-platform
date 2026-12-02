from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from time import perf_counter
from uuid import uuid4
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.core import storage
from app.models import Examination, ImagingSeries, ImagingStudy, ImportJob, Patient, now
from . import parsing as imaging_service, storage as artifacts

MODALITY_LABELS = {"MRI":"MRI", "CT":"CT", "PET":"PSMA PET"}


class ImportTiming:
    def __init__(self):
        self.started = perf_counter()
        self.elapsed: dict[str, float] = {}
        self.dicom_files = 0
        self.zip_uncompressed_bytes = 0

    @contextmanager
    def measure(self, phase: str):
        started = perf_counter()
        try:
            yield
        finally:
            seconds = perf_counter() - started
            self.elapsed[phase] = self.elapsed.get(phase, 0.0) + seconds

    def stage_seconds(self) -> dict[str, float]:
        return {phase: round(seconds, 3) for phase, seconds in self.elapsed.items()}


def clear_classification_notice(series):
    if series.file_format == 'nifti':
        notices = {'已按文件名建议分类，请核对', '文件名未明确标识序列类型，请选择分类', 'NIfTI 无法仅凭内容确定序列类型，请人工确认'}
        series.error = '；'.join(part for part in series.error.split('；') if part not in notices)

def complete_import(db, job, exam, parsed, *, timing: ImportTiming | None = None):
    timing = timing if timing is not None else ImportTiming()
    failed = [s for s in parsed if s.conversion_status != "ready"]
    job.status = "failed" if failed else "ready"
    job.progress, job.finished_at, job.parsed_files = 100, now(), len(parsed)
    job.error = (f"原始影像已保存；{len(failed)} 个序列的模型输入转换失败，请查看序列列表：" + failed[0].conversion_error)[:480] if failed else ""
    with timing.measure("manifest_and_commit"):
        db.flush()
        artifacts.write_manifest(db, exam)
        db.commit()


def _read_uploaded_dicom(item: tuple[Path, str]) -> imaging_service.DicomRecord | None:
    path, filename = item
    record = imaging_service._read_dicom_record(path, prepare_conversion=True)
    if record is not None:
        record.filename = filename
    return record


def parse_uploads(paths: list[Path], staging: Path, modality: str, patient: Patient, exam: Examination, db: Session,
                  *, timing: ImportTiming | None = None) -> list[ImagingSeries]:
    """把上传的文件解析成 ImagingStudy / ImagingSeries / ImagingFile 记录。

    跳过非影像附带文件；损坏 NIfTI/ZIP、模态冲突和不安全归档使整批失败，
    并清理本批产生的影像目录，由调用方回滚数据库事务。
    """
    import shutil
    import zipfile

    timing = timing if timing is not None else ImportTiming()
    with timing.measure("examination_lock"):
        db.scalar(select(Examination).where(Examination.id == exam.id).with_for_update())
    dicom_paths: list[tuple[Path, str]] = []
    nifti_paths: list[Path] = []
    created_dirs: list[Path] = []
    archive_bytes = archive_members = 0
    try:
        for index, path in enumerate(paths):
            lowered = path.name.lower()
            if lowered.endswith(".zip"):
                # 先统一校验，安全错误不能作为“非 DICOM”静默吞掉。
                with timing.measure("zip_extraction"), zipfile.ZipFile(path) as archive:
                    members = archive.infolist()
                    imaging_service._validate_archive(members)
                    files = [member for member in members if not member.is_dir()]
                    archive_bytes += sum(member.file_size for member in files)
                    archive_members += len(files)
                    if archive_bytes > storage.MAX_ARCHIVE_UNCOMPRESSED_BYTES:
                        raise imaging_service.ParseError(f"本批 ZIP 解压后总大小超过上限（{storage.MAX_ARCHIVE_UNCOMPRESSED_BYTES / 1024**3:g} GiB）")
                    if archive_members > storage.MAX_ARCHIVE_MEMBERS:
                        raise imaging_service.ParseError(f"本批 ZIP 文件数量超过上限（{storage.MAX_ARCHIVE_MEMBERS} 个）")
                    archive_dir = staging / f"archive-{index}"
                    archive_dir.mkdir(parents=True, exist_ok=True)
                    for member_index, member in enumerate(members):
                        if member.is_dir() or member.filename.startswith("__MACOSX"):
                            continue
                        name = imaging_service._safe_archive_path(member.filename)
                        is_nifti = imaging_service._looks_like_nifti(name.name)
                        if is_nifti:
                            destination = archive_dir / f"{member_index:06d}" / name.name
                            destination.parent.mkdir(exist_ok=True)
                        else:
                            # Keep the supplied filename separately and use one
                            # flat, collision-free staging directory per archive.
                            destination = archive_dir / f"{member_index:06d}.dcm"
                        with archive.open(member) as source, destination.open("wb") as out:
                            shutil.copyfileobj(source, out)
                        if is_nifti:
                            nifti_paths.append(destination)
                        else:
                            dicom_paths.append((destination, name.name))
            elif lowered.endswith((".nii", ".nii.gz")):
                nifti_paths.append(path)
            else:
                dicom_paths.append((path, path.name))
        timing.zip_uncompressed_bytes = archive_bytes
        with timing.measure("dicom_headers"):
            if modality in {"CT", "PET"} and len(dicom_paths) >= 128:
                # Overlap filesystem reads of freshly staged slices. Processing
                # results in input order preserves grouping and SOP deduplication.
                with ThreadPoolExecutor(max_workers=4) as pool:
                    records = [record for record in pool.map(_read_uploaded_dicom, dicom_paths) if record is not None]
            else:
                records = [record for record in map(_read_uploaded_dicom, dicom_paths) if record is not None]
        timing.dicom_files = len(records)
        # 同批 DICOM 全部汇总后再按 Study/Series 分组，避免逐文件覆盖切片。
        produced = _store_dicom(records, modality, patient, exam, db, created_dirs, timing=timing)
        produced.extend(_store_nifti(nifti_paths, modality, patient, exam, db, created_dirs, timing=timing))
        if not produced:
            raise imaging_service.ParseError("没有解析出任何有效的 DICOM 或 NIfTI 序列")
        return produced
    except Exception as error:
        for directory in reversed(created_dirs):
            artifacts.remove_artifact(directory)
        if isinstance(error, zipfile.BadZipFile):
            raise imaging_service.ParseError("ZIP 文件损坏或格式不正确") from error
        raise


def cleanup_staging(staging: Path) -> None:
    """清理暂存目录（解析成功后由后台任务调用）。"""
    if staging.exists():
        storage.remove_tree(staging)


def _validate_modality(modality: str, detected: str, label: str) -> None:
    """校验 DICOM 检测到的模态与所选导入模块是否匹配，不匹配抛 ParseError。

    - MRI 模块：只收 MRI，拒绝 CT / PET 混入（用户核心诉求）。
    - PET/CT 一体模块：CT 与 PET 互通，仅拒绝 MRI 混入。
    """
    if detected == "other" or detected == modality:
        return
    if modality == "MRI":
        raise imaging_service.ParseError(
            f"模态不匹配：当前为「MRI」模块，但文件实际为"
            f"「{MODALITY_LABELS.get(detected, detected)}」序列「{label}」，"
            "请勿将 CT / PET 影像导入磁共振模块。"
        )
    if modality in ("CT", "PET") and detected == "MRI":
        raise imaging_service.ParseError(
            f"模态不匹配：当前为「PSMA PET/CT」模块，但文件实际为"
            "「MRI」序列「{label}」，请勿将磁共振影像导入 PET/CT 模块。"
        )


def _store_dicom(records, modality: str, patient: Patient, exam: Examination, db: Session,
                 created_dirs: list[Path] | None = None, *, timing: ImportTiming | None = None) -> list[ImagingSeries]:
    """把 DICOM 记录按 Study/Series 组织后落库，并复制文件到存储卷。

    先对全部序列做模态预检，任一不匹配即抛 ParseError 拒绝整批导入，
    避免部分序列落库/复制后才失败产生残留。
    """
    timing = timing if timing is not None else ImportTiming()
    ordered_groups = []
    with timing.measure("dicom_series_grouping"):
        # 预检：全部序列模态一致后才开始落库与复制。
        for group in imaging_service.group_series(records).values():
            deduplicated = list({rec.sop_uid: rec for rec in group}.values())
            ordered = imaging_service.sort_records(deduplicated)
            detected_modalities = set()
            for rec in ordered:
                detected = imaging_service.classify_modality(rec)
                detected_modalities.add(detected)
                _validate_modality(modality, detected, rec.series_description or rec.series_uid)
            if len(detected_modalities) > 1:
                raise imaging_service.ParseError("同一 DICOM 序列内混合了不同模态，请检查文件")
            ordered_groups.append((ordered, detected_modalities.pop()))

    produced: list[ImagingSeries] = []
    for ordered, detected in ordered_groups:
        first = ordered[0]
        actual_modality = detected if detected != "other" else modality

        study = ImagingStudy(
            examination_id=exam.id, patient_id=patient.id, study_uid=first.study_uid,
            study_date=first.study_date, study_description=first.series_description,
            modality=actual_modality, volume_id="v01", source="dicom",
        )
        db.add(study)
        db.flush()

        series = ImagingSeries(
            study_id=study.id, series_uid=first.series_uid, modality=actual_modality,
            series_type=imaging_service.classify_mri(first) if actual_modality == "MRI" else actual_modality,
            series_description=first.series_description, protocol_name=first.protocol_name,
            file_format="dicom", slice_count=len(ordered), width=first.columns, height=first.rows,
            pixel_spacing="\\".join(f"{v}" for v in first.pixel_spacing) if first.pixel_spacing else "",
            slice_thickness=f"{first.slice_thickness}" if first.slice_thickness else "",
            position=list(first.position) if first.position else [],
            orientation=list(first.orientation) if first.orientation else [],
            volume_id="v01", parse_status="ready", review_status="pending", auto_classified=True,
        )
        db.add(series)
        db.flush()

        artifacts.store_dicom(db, series, exam, ordered, created_dirs if created_dirs is not None else [], timing=timing)
        produced.append(series)
    return produced


def _store_nifti(paths: list[Path], modality: str, patient: Patient, exam: Examination, db: Session,
                 created_dirs: list[Path] | None = None, *, timing: ImportTiming | None = None) -> list[ImagingSeries]:
    """把 NIfTI 文件落库（允许用户指定模态与序列类型，系统只给建议）。"""
    produced: list[ImagingSeries] = []
    for path in paths:
        actual_modality, series_type = imaging_service.classify_nifti_name(path.name, modality)
        _validate_modality(modality, actual_modality, path.name)
        parsed = imaging_service.parse_nifti(path, actual_modality, series_type)
        study_uid = f"nifti-{uuid4().hex[:12]}"
        series_uid = f"nifti-{uuid4().hex[:12]}"
        study = ImagingStudy(
            examination_id=exam.id, patient_id=patient.id, study_uid=study_uid,
            study_date="", study_description=path.name, modality=actual_modality, volume_id="v01",
            source="nifti",
        )
        db.add(study)
        db.flush()

        series = ImagingSeries(
            study_id=study.id, series_uid=series_uid, modality=actual_modality, series_type=series_type,
            series_description=path.name, protocol_name="", file_format="nifti",
            slice_count=parsed.slice_count, width=parsed.width, height=parsed.height,
            pixel_spacing=parsed.pixel_spacing, slice_thickness=parsed.slice_thickness,
            position=[], orientation=parsed.orientation, volume_id="v01",
            parse_status="ready", review_status="needs_review", auto_classified=False,
            error="；".join(["已按文件名建议分类，请核对" if series_type != "other" else "文件名未明确标识序列类型，请选择分类", *parsed.warnings]),
        )
        db.add(series)
        db.flush()

        artifacts.store_nifti(db, series, exam, path, created_dirs if created_dirs is not None else [], timing=timing)
        produced.append(series)
    return produced


