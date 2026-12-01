"""影像导入、序列、核查与预览接口。"""

import secrets
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter
from fastapi import Depends
from fastapi import HTTPException
from fastapi import Query
from fastapi import Request
from fastapi import UploadFile
from fastapi.responses import Response
from fastapi.responses import FileResponse
from sqlalchemy import func
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import storage
from app.models import Examination
from app.models import ImagingFile
from app.models import ImagingSeries
from app.models import ImagingStudy
from app.models import ImportJob
from app.models import Patient
from app.models import User
from app.models import now
from app.modules.imaging.schemas import SeriesClassificationInput
from app.modules.imaging.schemas import NiftiIntensityInput
from app.core.security import audit
from app.core.security import db_session
from app.core.security import require_roles
from app.core.uploads import ImagingUploadRoute
from app.modules.imaging import parsing as imaging_service
from app.modules.imaging import storage as artifacts

from .importing import complete_import, parse_uploads, cleanup_staging, clear_classification_notice
from .previews import _dicom_slice_png, _nifti_slice_png
from .review import review_issue

router = APIRouter(prefix="/examinations", tags=["影像导入"], route_class=ImagingUploadRoute)
clinical = require_roles("doctor", "admin")

MODALITY_LABELS = {"MRI": "MRI", "CT": "CT", "PET": "PSMA PET"}


@router.get("/imaging/limits", dependencies=[Depends(clinical)])
def imaging_limits():
    return {"max_upload_bytes": storage.MAX_UPLOAD_BYTES, "max_archive_members": storage.MAX_ARCHIVE_MEMBERS,
            "max_archive_uncompressed_bytes": storage.MAX_ARCHIVE_UNCOMPRESSED_BYTES,
            "max_archive_compression_ratio": storage.MAX_ARCHIVE_COMPRESSION_RATIO}


def _job_no() -> str:
    return f"IMP-{now():%Y%m%d}-{secrets.token_hex(3).upper()}"


def _get_examination(db: Session, examination_id: int, lock: bool = False, bump_revision: bool = True) -> Examination:
    exam = db.scalar(select(Examination).where(Examination.id == examination_id).with_for_update()) if lock else db.get(Examination, examination_id)
    if exam is None:
        raise HTTPException(404, "检查记录不存在")
    if lock:
        from app.modules.analysis.service import ensure_analysis_idle
        ensure_analysis_idle(db, examination_id)
        if (exam.workflow or {}).get('archived_report_id'):
            raise HTTPException(409, '检查已归档')
        if bump_revision:
            exam.workflow = {**(exam.workflow or {}), 'revision': (exam.workflow or {}).get('revision', 0) + 1}
    return exam


def _series_view(series: ImagingSeries) -> dict:
    metadata = artifacts.model_input_metadata(series)
    input_url = None
    if series.nifti_path and series.conversion_status == 'ready':
        from .standardization import file_version
        path = storage.absolute_path(series.volume_id, series.nifti_path)
        if path.is_file():
            input_url = f'/api/examinations/{series.study.examination_id}/imaging/series/{series.id}/model-input?v={file_version(path)}'
    return {
        "id": series.id,
        "study_id": series.study_id,
        "series_uid": series.series_uid,
        "modality": series.modality,
        "series_type": series.series_type,
        "series_description": series.series_description,
        "protocol_name": series.protocol_name,
        "file_format": series.file_format,
        "slice_count": series.slice_count,
        "width": series.width,
        "height": series.height,
        "pixel_spacing": series.pixel_spacing,
        "slice_thickness": series.slice_thickness,
        "parse_status": series.parse_status,
        "review_status": series.review_status,
        "auto_classified": series.auto_classified,
        "error": series.error,
        "created_at": series.created_at,
        "original_path": series.relative_path,
        "nifti_path": series.nifti_path,
        "conversion_status": series.conversion_status,
        "conversion_error": series.conversion_error,
        "model_input_metadata": artifacts.public_metadata(metadata),
        "model_input_url": input_url,
        "standard_shape": metadata.get('shape', metadata.get('geometry', {}).get('shape', [])),
    }




@router.get("/{examination_id}/imaging/summary", dependencies=[Depends(clinical)])
def imaging_summary(examination_id: int, db: Session = Depends(db_session)):
    """检查的影像总览：每个序列类型（T2WI/DWI/ADC/CT/PET/other）的序列数、切片数与代表序列信息。

    轻量聚合查询，供检查详情页秒开使用；不含逐序列明细（明细走 /imaging/series）。
    """
    _get_examination(db, examination_id)
    result = {"MRI": {"count": 0, "ready": False, "series_count": 0}, "CT": {"count": 0, "ready": False, "series_count": 0}, "PET": {"count": 0, "ready": False, "series_count": 0}, "types": {}}
    # 每个序列类型的序列数、总切片数
    rows = db.execute(
        select(ImagingSeries.modality, ImagingSeries.series_type, func.count(ImagingSeries.id), func.sum(ImagingSeries.slice_count))
        .join(ImagingStudy, ImagingSeries.study_id == ImagingStudy.id)
        .where(ImagingStudy.examination_id == examination_id)
        .group_by(ImagingSeries.modality, ImagingSeries.series_type)
    ).all()
    # 每个序列类型的代表序列（取 id 最小的一个，用于展示描述/尺寸/格式）
    rep_rows = db.scalars(
        select(ImagingSeries)
        .join(ImagingStudy, ImagingSeries.study_id == ImagingStudy.id)
        .where(ImagingStudy.examination_id == examination_id)
        .order_by(ImagingSeries.id)
    ).all()
    rep_map: dict[tuple[str, str], ImagingSeries] = {}
    for s in rep_rows:
        stype = s.series_type or "other"
        rep_map.setdefault((s.modality, stype), s)

    for modality, series_type, series_count, total_slices in rows:
        stype = series_type or "other"
        rep = rep_map.get((modality, stype))
        key = stype if stype in {"T2WI", "DWI", "ADC", "CT", "PET"} else f"{modality}:{stype}"
        result["types"][key] = {
            "series_type": stype,
            "series_count": int(series_count or 0),
            "count": int(total_slices or 0),
            "ready": int(series_count or 0) > 0,
            "description": rep.series_description if rep else "",
            "width": rep.width if rep else 0,
            "height": rep.height if rep else 0,
            "file_format": rep.file_format if rep else "",
            "modality": modality,
        }
        # 归类到三大模态用于兼容
        modality_key = modality
        result[modality_key]["series_count"] += int(series_count or 0)
        result[modality_key]["count"] += int(total_slices or 0)
        result[modality_key]["ready"] = True
    return result


@router.get("/{examination_id}/imaging/series", dependencies=[Depends(clinical)])
def list_series(examination_id: int, db: Session = Depends(db_session)):
    """检查下所有序列（核查列表）。"""
    _get_examination(db, examination_id)
    series_rows = db.scalars(
        select(ImagingSeries)
        .join(ImagingStudy, ImagingSeries.study_id == ImagingStudy.id)
        .where(ImagingStudy.examination_id == examination_id)
        .order_by(ImagingSeries.id)
    ).all()
    return {"items": [_series_view(s) for s in series_rows]}


@router.post("/{examination_id}/imaging/upload", status_code=201)
async def upload_imaging(
    examination_id: int,
    request: Request,
    files: list[UploadFile],
    modality: str = Query("MRI", pattern="^(MRI|CT|PET)$"),
    user: User = Depends(clinical),
    db: Session = Depends(db_session),
):
    """上传影像文件（支持 DICOM / NIfTI / ZIP）。

    接口只负责落盘暂存并投递后台解析任务，立即返回 job_id；解析由 Celery Worker
    异步执行，前端通过 /imaging/jobs 轮询进度，避免大文件上传时阻塞请求。
    """
    exam = _get_examination(db, examination_id, lock=True)
    patient = db.get(Patient, exam.patient_id)
    if patient is None:
        raise HTTPException(404, "患者不存在")

    job = ImportJob(job_no=_job_no(), examination_id=exam.id, patient_id=patient.id, modality=modality, status="uploading", progress=0, total_files=len(files), parsed_files=0, created_by=user.id)
    db.add(job)
    db.flush()
    job_id = job.id

    # 落盘到暂存区
    staging = storage.exam_dir("v01", patient.id, exam.id, exam.exam_date) / ".staging" / job.job_no
    staging.mkdir(parents=True, exist_ok=True)
    saved_paths: list[Path] = []
    total_size = 0
    try:
        for index, upload in enumerate(files):
            if upload.filename is None:
                continue
            safe_name = Path(upload.filename).name
            target = staging / "uploads" / f"{index:06d}" / safe_name
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("wb") as out:
                while True:
                    chunk = await upload.read(1024 * 1024)
                    if not chunk:
                        break
                    total_size += len(chunk)
                    if total_size > storage.MAX_UPLOAD_BYTES:
                        raise HTTPException(413, f"上传文件总大小超过上限（{storage.MAX_UPLOAD_BYTES / 1024**3:g} GiB）")
                    out.write(chunk)
            saved_paths.append(target)
    except Exception:
        job.status, job.error, job.finished_at = "failed", "上传超限或中断", now()
        db.commit()
        cleanup_staging(staging)
        raise
    finally:
        for upload in files:
            await upload.close()

    if not saved_paths:
        job.status, job.error, job.finished_at = "failed", "未收到有效文件", now()
        db.commit()
        cleanup_staging(staging)
        raise HTTPException(400, "未收到有效文件")

    job.status = "queued"
    job.total_files = len(saved_paths)
    audit(db, request, user, "导入影像", exam.exam_number, f"{modality} / {len(saved_paths)} 个文件")
    db.commit()

    # 投递后台解析任务（broker 不可用时回退为同步解析，保证功能可用）
    from app.modules.imaging.tasks import dispatch_imaging_import

    try:
        dispatch_imaging_import(job_id)
    except Exception:
        # 降级：同步解析
        job = db.get(ImportJob, job_id)
        try:
            parsed = parse_uploads(saved_paths, staging, modality, patient, exam, db)
            complete_import(db, job, exam, parsed)
            cleanup_staging(staging)
            return {"job_id": job_id, "job_no": job.job_no, "status": job.status, "series": [_series_view(s) for s in parsed]}
        except Exception as error:
            db.rollback()
            job = db.get(ImportJob, job_id)
            job.status, job.error, job.finished_at = "failed", str(error), now()
            db.commit()
            cleanup_staging(staging)
            if isinstance(error, imaging_service.ParseError):
                raise HTTPException(422, str(error)) from error
            raise HTTPException(500, "影像解析失败，请检查文件后重试") from error

    return {"job_id": job_id, "job_no": job.job_no, "status": "queued", "series": []}




@router.get("/{examination_id}/imaging/series/{series_id}/model-input", dependencies=[Depends(clinical)])
def download_model_input(examination_id: int, series_id: int, request: Request, v: str | None = Query(None, max_length=64), db: Session = Depends(db_session)):
    series = db.get(ImagingSeries, series_id)
    if series is None or series.study.examination_id != examination_id:
        raise HTTPException(404, "序列不存在")
    if series.conversion_status != "ready" or not series.nifti_path:
        raise HTTPException(409, "模型输入尚未就绪")
    path = storage.absolute_path(series.volume_id, series.nifti_path)
    if not path.is_file():
        raise HTTPException(404, "模型输入文件不存在")
    from .standardization import file_version
    if v is not None and v != file_version(path):
        raise HTTPException(409, '影像文件已更新，请刷新影像目录后重新打开')
    from app.modules.reading.streaming import slice_response
    return slice_response(path, request) or FileResponse(path, filename=path.name, media_type="application/gzip")














@router.patch("/{examination_id}/imaging/series/{series_id}", dependencies=[Depends(clinical)])
def update_series_classification(
    examination_id: int,
    series_id: int,
    payload: SeriesClassificationInput,
    request: Request,
    user: User = Depends(clinical),
    db: Session = Depends(db_session),
):
    """人工修改序列分类（不覆盖原始元数据）。"""
    exam = _get_examination(db, examination_id, lock=True)
    series = db.get(ImagingSeries, series_id)
    if series is None or series.study.examination_id != examination_id:
        raise HTTPException(404, "序列不存在")
    new_type = payload.series_type or series.series_type
    expected_modality = {"T2WI": "MRI", "DWI": "MRI", "ADC": "MRI", "MRI": "MRI", "CT": "CT", "PET": "PET"}.get(new_type)
    new_modality = payload.modality or expected_modality or series.modality
    if expected_modality and new_modality != expected_modality:
        raise HTTPException(422, "序列类型与模态不匹配")
    series.modality = new_modality
    if payload.series_type:
        series.series_type = new_type
        series.auto_classified = False
        series.review_status = "confirmed"
        clear_classification_notice(series)
    audit(db, request, user, "修改序列分类", f"series {series_id}", f"{series.series_type}")
    artifacts.rename_assets(db, series, exam)
    artifacts.write_manifest(db, exam)
    db.commit()
    return _series_view(series)


@router.post("/{examination_id}/imaging/series/{series_id}/confirm", dependencies=[Depends(clinical)])
def confirm_series(examination_id: int, series_id: int, request: Request, user: User = Depends(clinical), db: Session = Depends(db_session)):
    """确认序列核查通过。"""
    exam = _get_examination(db, examination_id, lock=True, bump_revision=False)
    series = db.get(ImagingSeries, series_id)
    if series is None or series.study.examination_id != examination_id:
        raise HTTPException(404, "序列不存在")
    issue = review_issue(series)
    if issue:
        raise HTTPException(409, issue)
    if series.review_status != 'confirmed':
        exam.workflow = {**(exam.workflow or {}), 'revision': (exam.workflow or {}).get('revision', 0) + 1}
        series.review_status = "confirmed"
    clear_classification_notice(series)
    audit(db, request, user, "确认序列", f"series {series_id}")
    artifacts.write_manifest(db, exam)
    db.commit()
    return _series_view(series)


@router.patch("/{examination_id}/imaging/series/{series_id}/intensity")
def update_nifti_intensity(examination_id: int, series_id: int, payload: NiftiIntensityInput,
    request: Request, user: User = Depends(clinical), db: Session = Depends(db_session)):
    import json
    exam = _get_examination(db, examination_id, lock=True)
    _ensure_imports_finished(db, examination_id)
    series = db.get(ImagingSeries, series_id)
    if series is None or series.study.examination_id != examination_id:
        raise HTTPException(404, '序列不存在')
    if series.file_format != 'nifti' or series.conversion_status != 'ready' or not series.nifti_path:
        raise HTTPException(409, '仅支持设置已就绪 NIfTI 的强度约定')
    if not payload.space.startswith(series.modality.lower() + '_'):
        raise HTTPException(422, '强度单位与模态不匹配，请先确认序列分类')
    path = artifacts.model_input_metadata_path(storage.absolute_path(series.volume_id, series.nifti_path))
    previous = path.read_bytes() if path.exists() else None
    metadata = artifacts.model_input_metadata(series)
    metadata['intensity'] = {**payload.model_dump(), 'confirmed_by': user.id, 'confirmed_at': now().isoformat()}
    pending = path.with_name(f'.{path.name}.{uuid4().hex}.tmp')
    try:
        pending.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding='utf-8')
        pending.replace(path)
        audit(db, request, user, '设置 NIfTI 强度', f'series {series_id}', payload.model_dump_json())
        artifacts.write_manifest(db, exam)
        db.commit()
    except Exception:
        db.rollback()
        if previous is None:
            path.unlink(missing_ok=True)
        else:
            path.write_bytes(previous)
        raise
    finally:
        pending.unlink(missing_ok=True)
    return _series_view(series)


@router.get("/{examination_id}/imaging/series/{series_id}/files", dependencies=[Depends(clinical)])
def list_series_files(examination_id: int, series_id: int, db: Session = Depends(db_session)):
    """序列下的文件列表（用于预览浏览切片）。"""
    _get_examination(db, examination_id)
    series = db.get(ImagingSeries, series_id)
    if series is None or series.study.examination_id != examination_id:
        raise HTTPException(404, "序列不存在")
    files = db.scalars(select(ImagingFile).where(ImagingFile.series_id == series_id).order_by(ImagingFile.archive_member, ImagingFile.relative_path, ImagingFile.id)).all()
    return {"items": [{"id": f.id, "filename": f.filename, "file_size": f.file_size, "instance_number": f.instance_number, "file_format": f.file_format} for f in files]}


@router.get("/{examination_id}/imaging/series/{series_id}/preview", dependencies=[Depends(clinical)])
def preview_series(examination_id: int, series_id: int, index: int = Query(0, ge=0), db: Session = Depends(db_session)):
    """返回序列某一切片的预览图（从实际解析数据生成 PNG）。"""
    _get_examination(db, examination_id)
    series = db.get(ImagingSeries, series_id)
    if series is None or series.study.examination_id != examination_id:
        raise HTTPException(404, "序列不存在")
    # Once converted, every preview uses the same native slice index as analysis.
    if series.conversion_status == 'ready' and series.nifti_path:
        absolute = storage.absolute_path(series.volume_id, series.nifti_path)
        png = _nifti_slice_png(absolute, index, series)
        if png is None:
            raise HTTPException(404, '无法生成预览')
        return Response(png, media_type='image/png')
    is_nifti = series.file_format == "nifti"
    idx = min(index, max(series.slice_count - 1, 0)) if is_nifti else index
    ordering = (ImagingFile.archive_member, ImagingFile.relative_path, ImagingFile.id)
    files = select(ImagingFile).where(ImagingFile.series_id == series_id).limit(1)
    target = db.scalar(files.order_by(*ordering).offset(0 if is_nifti else min(idx, 2**63 - 1)))
    if target is None and not is_nifti and idx:
        target = db.scalar(files.order_by(*(column.desc() for column in ordering)))
    if target is None:
        raise HTTPException(404, "序列无文件")
    absolute = storage.absolute_path(target.volume_id, target.relative_path)
    if target.file_format == "nifti":
        png_path = _nifti_slice_png(absolute, idx, series)
    elif target.archive_member:
        import shutil
        import zipfile
        with artifacts._native_temp() as directory:
            extracted = Path(directory) / "slice.dcm"
            with zipfile.ZipFile(absolute) as archive, archive.open(target.archive_member) as source, extracted.open("wb") as out:
                shutil.copyfileobj(source, out)
            png_path = _dicom_slice_png(extracted, series)
    else:
        png_path = _dicom_slice_png(absolute, series)
    if png_path is None:
        raise HTTPException(404, "无法生成预览")
    return Response(png_path, media_type="image/png")








@router.get("/{examination_id}/imaging/jobs", dependencies=[Depends(clinical)])
def list_import_jobs(examination_id: int, db: Session = Depends(db_session)):
    _get_examination(db, examination_id)
    jobs = db.scalars(select(ImportJob).where(ImportJob.examination_id == examination_id).order_by(ImportJob.created_at.desc(), ImportJob.id.desc())).all()
    return {"items": [{"id": j.id, "job_no": j.job_no, "modality": j.modality, "status": j.status, "progress": j.progress, "total_files": j.total_files, "parsed_files": j.parsed_files, "error": j.error, "created_at": j.created_at, "finished_at": j.finished_at} for j in jobs]}


def _remove_series_full(db: Session, series: ImagingSeries) -> list[Path]:
    """删除一个序列及其文件、Study（若空），返回待删除的磁盘目录。"""
    files = db.scalars(select(ImagingFile).where(ImagingFile.series_id == series.id)).all()
    for f in files:
        db.delete(f)
    series_dir = storage.absolute_path(series.volume_id, series.relative_path) if series.relative_path else None
    # 兼容旧版逐文件导入留下的共享目录，保留仍有记录引用的原始文件。
    shared = db.scalar(select(func.count()).select_from(ImagingSeries).where(ImagingSeries.id != series.id, ImagingSeries.volume_id == series.volume_id, ImagingSeries.relative_path == series.relative_path))
    study = series.study
    db.delete(series)
    remaining = db.scalar(select(func.count()).select_from(ImagingSeries).where(ImagingSeries.study_id == study.id))
    if remaining == 0:
        db.delete(study)
    paths = [series_dir] if series_dir and not shared else []
    if series.nifti_path:
        nifti = storage.absolute_path(series.volume_id, series.nifti_path)
        paths.extend([nifti, artifacts.model_input_metadata_path(nifti)])
    return paths


@router.delete("/{examination_id}/imaging/series/{series_id}", dependencies=[Depends(clinical)])
def remove_series(examination_id: int, series_id: int, request: Request, user: User = Depends(clinical), db: Session = Depends(db_session)):
    """移除误导入的序列（二次确认由前端完成，后端直接删除并记录审计）。"""
    exam = _get_examination(db, examination_id, lock=True)
    series = db.get(ImagingSeries, series_id)
    if series is None or series.study.examination_id != examination_id:
        raise HTTPException(404, "序列不存在")
    series_dir = _remove_series_full(db, series)
    audit(db, request, user, "移除序列", f"series {series_id}", series.series_description)
    db.commit()
    for path in series_dir:
        artifacts.remove_artifact(path)
    artifacts.write_manifest(db, exam)
    db.commit()
    return {"ok": True}


@router.delete("/{examination_id}/imaging/by-modality", dependencies=[Depends(clinical)])
def remove_by_modality(
    examination_id: int,
    request: Request,
    modality: str = Query(..., pattern="^(MRI|CT|PET)$"),
    series_type: str | None = Query(None),
    user: User = Depends(clinical),
    db: Session = Depends(db_session),
):
    """删除某模态（可选指定序列类型）下该检查的所有序列，用于单独模态的删除/重新导入。"""
    exam = _get_examination(db, examination_id, lock=True)
    _ensure_imports_finished(db, examination_id)
    query = (
        select(ImagingSeries)
        .join(ImagingStudy, ImagingSeries.study_id == ImagingStudy.id)
        .where(ImagingStudy.examination_id == examination_id)
        .where(ImagingSeries.modality == modality)
    )
    if series_type:
        query = query.where(ImagingSeries.series_type == series_type)
    series_rows = db.scalars(query).all()
    dirs_to_remove = []
    for series in series_rows:
        d = _remove_series_full(db, series)
        if d:
            dirs_to_remove.extend(d)
    audit(db, request, user, "移除模态影像", f"examination {examination_id}", f"{modality}{'/' + series_type if series_type else ''} / {len(series_rows)} 个序列")
    db.commit()
    for path in dirs_to_remove:
        artifacts.remove_artifact(path)
    artifacts.write_manifest(db, exam)
    db.commit()
    return {"ok": True, "removed": len(series_rows)}


@router.delete("/{examination_id}/imaging/all", dependencies=[Depends(clinical)])
def clear_imaging(examination_id: int, request: Request, user: User = Depends(clinical), db: Session = Depends(db_session)):
    """清空检查下所有影像序列（总体删除/重新导入）。"""
    exam = _get_examination(db, examination_id, lock=True)
    _ensure_imports_finished(db, examination_id)
    series_rows = db.scalars(
        select(ImagingSeries)
        .join(ImagingStudy, ImagingSeries.study_id == ImagingStudy.id)
        .where(ImagingStudy.examination_id == examination_id)
    ).all()
    dirs_to_remove = []
    for series in series_rows:
        d = _remove_series_full(db, series)
        if d:
            dirs_to_remove.extend(d)
    audit(db, request, user, "清空影像", f"examination {examination_id}", f"{len(series_rows)} 个序列")
    db.commit()
    for path in dirs_to_remove:
        artifacts.remove_artifact(path)
    artifacts.write_manifest(db, exam)
    db.commit()
    return {"ok": True, "removed": len(series_rows)}


def _ensure_imports_finished(db: Session, examination_id: int) -> None:
    active = db.scalar(select(func.count()).select_from(ImportJob).where(ImportJob.examination_id == examination_id, ImportJob.status.in_(["uploading", "queued", "parsing"])))
    if active:
        raise HTTPException(409, "影像正在导入，请等待导入结束后再清空")
