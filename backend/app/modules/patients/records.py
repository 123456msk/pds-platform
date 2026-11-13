"""Patient revisions and deletion planning; storage is cleaned only within registered roots."""
import hashlib
import json
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.core import storage
from app.models import AnalysisJob, Case, Examination, ImagingFile, ImagingSeries, ImagingStudy, ImportJob, Patient, Report

ACTIVE_IMPORTS = ("uploading", "queued", "parsing")
ACTIVE_ANALYSES = ("queued", "running", "retrying")


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def patient_revision(patient: Patient) -> str:
    return digest([patient.id, patient.patient_number, patient.name, patient.sex, patient.age, patient.phone, patient.notes, patient.updated_at])


def plan_deletion(db: Session, patient: Patient, exams: list[Examination], *, whole_patient: bool):
    ids = [exam.id for exam in exams]
    scope = lambda model: model.patient_id == patient.id if whole_patient else model.examination_id.in_(ids)
    studies = select(ImagingStudy.id).where(scope(ImagingStudy))
    counts = {"examinations": len(ids)}
    for name, model, condition in (
        ("studies", ImagingStudy, scope(ImagingStudy)),
        ("series", ImagingSeries, ImagingSeries.study_id.in_(studies)),
        ("files", ImagingFile, ImagingFile.study_id.in_(studies)),
        ("imports", ImportJob, scope(ImportJob)),
        ("analyses", AnalysisJob, scope(AnalysisJob)),
        ("reports", Report, scope(Report)),
    ):
        counts[name] = db.scalar(select(func.count()).select_from(model).where(condition)) or 0
    imports = list(db.execute(select(ImportJob.id, ImportJob.status).where(scope(ImportJob)).order_by(ImportJob.id)).all())
    analyses = list(db.execute(select(AnalysisJob.id, AnalysisJob.status).where(scope(AnalysisJob)).order_by(AnalysisJob.id)).all())
    active_imports = sum(status in ACTIVE_IMPORTS for _, status in imports)
    active_analyses = sum(status in ACTIVE_ANALYSES for _, status in analyses)
    revision = digest([patient_revision(patient), ids, counts, [list(row) for row in imports], [list(row) for row in analyses]])
    return {"revision": revision, "examination_ids": ids, "counts": counts,
            "active_imports": active_imports, "active_analyses": active_analyses,
            "blocked": bool(active_imports or active_analyses)}


def check_deletion(plan: dict, expected_revision: str):
    if plan["blocked"]:
        raise HTTPException(409, "存在正在导入或分析的任务，请等待任务结束后再删除")
    if plan["revision"] != expected_revision:
        raise HTTPException(409, "患者或检查内容已变化，请重新查看删除范围并确认")


def deletion_paths(patient_id: int, exams: list[Examination], *, whole_patient: bool):
    """Include every registered volume, including folders from failed imports."""
    paths: list[Path] = []
    failures: list[str] = []
    for volume_id, volume in storage.load_volumes().items():
        try:
            configured = Path(volume["root"])
            if not configured.is_absolute():
                raise ValueError("Storage roots must be absolute")
            root = configured.resolve()
        except (OSError, RuntimeError, ValueError, KeyError):
            failures.append(volume_id)
            continue
        candidates = [root / f"PT{patient_id:04d}", root / f"PT{patient_id}"] if whole_patient else [
            path for exam in exams for path in (
                root / f"PT{patient_id:04d}" / f"{exam.exam_date:%Y-%m-%d}_EX{exam.id:04d}",
                root / f"PT{patient_id}" / f"EX{exam.id}",
            )
        ]
        for candidate in candidates:
            # Reject junction/symlink aliases, including aliases to a different patient.
            try:
                resolved = candidate.resolve()
            except (OSError, RuntimeError):
                failures.append(volume_id)
                continue
            if resolved != candidate or resolved == root or not resolved.is_relative_to(root):
                failures.append(volume_id)
            elif candidate not in paths:
                paths.append(candidate)
    return paths, failures


def delete_records(db: Session, patient_id: int, exams: list[Examination], *, whole_patient: bool):
    ids = [exam.id for exam in exams]
    legacy_ids = [exam.legacy_case_id for exam in exams if exam.legacy_case_id is not None]
    scope = lambda model: model.patient_id == patient_id if whole_patient else model.examination_id.in_(ids)
    study_ids = list(db.scalars(select(ImagingStudy.id).where(scope(ImagingStudy))))
    series_ids = list(db.scalars(select(ImagingSeries.id).where(ImagingSeries.study_id.in_(study_ids))))
    # Explicit child-first flushes also work with strict FK enforcement on MySQL/SQLite.
    db.execute(delete(ImagingFile).where(ImagingFile.study_id.in_(study_ids)))
    db.execute(delete(ImagingSeries).where(ImagingSeries.id.in_(series_ids)))
    db.execute(delete(ImagingStudy).where(ImagingStudy.id.in_(study_ids)))
    db.execute(delete(ImportJob).where(scope(ImportJob)))
    db.execute(delete(Report).where(scope(Report)))
    db.execute(delete(AnalysisJob).where(scope(AnalysisJob)))
    db.execute(delete(Examination).where(Examination.id.in_(ids)))
    if legacy_ids:
        db.execute(delete(Case).where(Case.id.in_(legacy_ids)))
    if whole_patient:
        db.execute(delete(Patient).where(Patient.id == patient_id))


def clean_paths(paths: list[Path], failures: list[str]) -> bool:
    cleaned = not failures
    for path in paths:
        # Revalidate after DB commit: a path may have been replaced while waiting.
        try:
            valid = path.resolve() == path
        except (OSError, RuntimeError):
            valid = False
        if not valid or not storage.remove_tree(path):
            cleaned = False
    return cleaned
