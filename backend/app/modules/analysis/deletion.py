"""Dependency-aware analysis deletion, with tombstones and confined file cleanup.

The job row is retained so an older result cannot become current after deletion.
Only job-owned analysis directories are eligible for cleanup; source images are
never inferred from artifact manifests or removed here.
"""
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat

from fastapi import HTTPException
from sqlalchemy import select

from app.core import storage
from app.core.security import audit
from app.models import AnalysisJob, Examination, Report, now

DELETED = 'deleted'
ACTIVE = {'queued', 'running', 'retrying'}


def _dependencies(job):
    return {value for value in (
        (job.input_snapshot or {}).get('parent_job_id'),
        (job.result or {}).get('edited_from_job_id'),
    ) if isinstance(value, int)}


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


def _rows(db, job_id, *, lock=False):
    original = db.get(AnalysisJob, job_id)
    if original is None:
        raise HTTPException(404, '分析记录不存在')
    statement = select(Examination).where(Examination.id == original.examination_id)
    exam = db.scalar(statement.with_for_update().execution_options(populate_existing=True) if lock else statement)
    if exam is None:
        raise HTTPException(404, '检查不存在')
    statement = select(AnalysisJob).where(AnalysisJob.examination_id == exam.id).order_by(AnalysisJob.id)
    jobs = list(db.scalars(statement.with_for_update().execution_options(populate_existing=True) if lock else statement))
    return exam, jobs, next(job for job in jobs if job.id == job_id)


def deletion_plan(db, job_id, *, lock=False):
    exam, jobs, original = _rows(db, job_id, lock=lock)
    if original.status == DELETED:
        return exam, [], [], {'already_deleted': True, 'job_id': job_id, 'jobs': [], 'reports': [], 'blocked': False,
            'reasons': [], 'revision': '', 'cleanup_pending': bool((original.result or {}).get('deletion', {}).get('cleanup_pending'))}
    affected = {job_id}
    while True:
        added = {job.id for job in jobs if job.status != DELETED and _dependencies(job) & affected} - affected
        if not added:
            break
        affected.update(added)
    selected = [job for job in jobs if job.id in affected and job.status != DELETED]
    statement = select(Report).where(Report.job_id.in_(affected)).order_by(Report.id)
    reports = list(db.scalars(statement.with_for_update().execution_options(populate_existing=True) if lock else statement))
    reasons = []
    if any(job.status in ACTIVE for job in jobs):
        reasons.append('本次检查仍有分析任务执行中，请等待结束或取消后再删除')
    if (exam.workflow or {}).get('archived_report_id'):
        reasons.append('检查已归档，不能删除分析记录')
    if any(report.status != 'draft' for report in reports):
        reasons.append('所选记录或其后续结果已被确认的诊断报告引用，不能删除')
    token = _digest([exam.id, exam.workflow, [[job.id, job.status, job.output_path, job.volume_id,
        job.input_snapshot, job.result] for job in jobs], [[report.id, report.status, report.updated_at] for report in reports]])
    return exam, selected, reports, {'already_deleted': False, 'job_id': job_id, 'revision': token,
        'jobs': [{'id': job.id, 'job_no': job.job_no, 'phase': (job.input_snapshot or {}).get('phase', ''),
            'status': job.status, 'is_selected': job.id == job_id} for job in selected],
        'reports': [{'id': report.id, 'status': report.status} for report in reports],
        'blocked': bool(reasons), 'reasons': reasons, 'cleanup_pending': False}


def _has_link(path: Path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, 'st_file_attributes', 0) & 0x400)


def job_directories(job, exam):
    """Resolve and verify lexical ownership before any recursive removal."""
    if not re.fullmatch(r'(?:JOB|EDIT)-[A-Za-z0-9-]{1,60}', job.job_no):
        raise ValueError('Invalid analysis directory name')
    configured = storage.resolve_volume(job.volume_id)
    if not configured.is_absolute():
        raise ValueError('Storage volume must be absolute')
    volume = configured.resolve()
    bases = [volume / f'PT{exam.patient_id:04d}' / f'{exam.exam_date:%Y-%m-%d}_EX{exam.id:04d}',
        volume / f'PT{exam.patient_id}' / f'EX{exam.id}']
    candidates = [base / 'analysis' / job.job_no for base in bases]
    for candidate in candidates:
        resolved = candidate.resolve()
        if resolved != candidate or not resolved.is_relative_to(volume) or resolved == volume:
            raise ValueError('Analysis directory aliases another path')
        cursor = candidate
        while cursor != volume:
            if _has_link(cursor):
                raise ValueError('Analysis directory contains a link')
            cursor = cursor.parent
    if job.output_path:
        output = storage.absolute_path(job.volume_id, job.output_path)
        if not any(output != candidate and output.is_relative_to(candidate) for candidate in candidates):
            raise ValueError('Output is outside its analysis directory')
    return candidates


def _clean_directory(path: Path):
    if not path.exists():
        return
    # Reject internal symlinks/junctions rather than relying on platform-specific
    # recursive-delete behavior. The affected record remains retryable.
    for directory, folders, files in os.walk(path, followlinks=False):
        if any(_has_link(Path(directory) / name) for name in [*folders, *files]):
            raise ValueError('Analysis files contain a link')
    shutil.rmtree(path)


def cleanup_deleted(db, exam, jobs):
    pending = []
    for job in jobs:
        info = deepcopy((job.result or {}).get('deletion', {}))
        if job.status != DELETED or not info.get('cleanup_pending'):
            continue
        try:
            for path in job_directories(job, exam):
                _clean_directory(path)
            info.update(cleanup_pending=False, cleaned_at=now().isoformat())
        except (OSError, ValueError, RuntimeError, storage.StorageError):
            pending.append(job.id)
        job.result = {**(job.result or {}), 'deletion': info}
    db.commit()
    return pending


def delete_analysis(db, request, user, job_id, revision):
    exam, jobs, reports, plan = deletion_plan(db, job_id, lock=True)
    if plan['already_deleted']:
        # An interrupted response or a Windows file lock can be retried safely.
        deleted = list(db.scalars(select(AnalysisJob).where(AnalysisJob.examination_id == exam.id,
            AnalysisJob.status == DELETED).with_for_update()))
        related = [job for job in deleted if job.id == job_id or (job.result or {}).get('deletion', {}).get('batch_root_job_id') == job_id]
        pending = cleanup_deleted(db, exam, related)
        return {'deleted': True, 'already_deleted': True, 'job_ids': [job.id for job in related], 'cleanup_pending': pending}
    if plan['blocked']:
        raise HTTPException(409, '；'.join(plan['reasons']))
    if plan['revision'] != revision:
        raise HTTPException(409, '分析记录或报告已变化，请重新查看删除范围后确认')
    try:
        for job in jobs:
            job_directories(job, exam)
    except (OSError, ValueError, RuntimeError, storage.StorageError):
        raise HTTPException(409, '结果存储路径异常，未删除任何记录，请联系管理员检查') from None
    timestamp = now().isoformat()
    for report in reports:
        db.delete(report)
    for job in jobs:
        previous = job.result or {}
        job.result = {'phase': previous.get('phase') or job.input_snapshot.get('phase'),
            'edited_from_job_id': previous.get('edited_from_job_id'),
            'deletion': {'batch_root_job_id': job_id, 'deleted_at': timestamp, 'deleted_by': user.id,
                'previous_status': job.status, 'cleanup_pending': True}}
        job.status, job.stage, job.run_token, job.lease_expires_at = DELETED, '已删除', '', None
    audit(db, request, user, '删除分析记录', exam.exam_number,
        f"删除 {len(jobs)} 条：{','.join(job.job_no for job in jobs[:8])}；草稿报告 {len(reports)} 份；保留原始影像")
    db.commit()  # Block reads and task redelivery before removing result files.
    pending = cleanup_deleted(db, exam, jobs)
    if pending:
        audit(db, request, user, '分析文件待清理', exam.exam_number, f'记录 ID：{pending}')
        db.commit()
    return {'deleted': True, 'already_deleted': False, 'job_ids': [job.id for job in jobs], 'cleanup_pending': pending}
