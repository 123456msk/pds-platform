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
from sqlalchemy import and_, or_, select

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


def _run_roots(jobs):
    by_id = {job.id: job for job in jobs}
    roots = {}
    for job in jobs:
        root, visited = job, set()
        while (root.result or {}).get('edited_from_job_id') and root.id not in visited:
            visited.add(root.id)
            parent = by_id.get(root.result['edited_from_job_id'])
            if parent is None:
                break
            root = parent
        roots[job.id] = (job.result or {}).get('analysis_run_id') or root.id
    return roots


def affected_job_ids(jobs, job_ids):
    """Expand visible analysis records and their descendant records exactly once."""
    roots = _run_roots(jobs)
    selected_roots = {roots[job_id] for job_id in job_ids}
    affected = {job.id for job in jobs if roots[job.id] in selected_roots}
    while True:
        descendants = {job.id for job in jobs if _dependencies(job) & affected}
        expanded_roots = {roots[job_id] for job_id in descendants}
        expanded = affected | {job.id for job in jobs if roots[job.id] in expanded_roots}
        if expanded == affected:
            return affected
        affected = expanded


def deletion_plan_many(db, examination_id, job_ids, *, lock=False):
    requested = sorted(set(job_ids))
    statement = select(Examination).where(Examination.id == examination_id)
    exam = db.scalar(statement.with_for_update().execution_options(populate_existing=True) if lock else statement)
    if exam is None:
        raise HTTPException(404, '检查不存在')
    statement = select(AnalysisJob).where(AnalysisJob.examination_id == exam.id).order_by(AnalysisJob.id)
    jobs = list(db.scalars(statement.with_for_update().execution_options(populate_existing=True) if lock else statement))
    if not requested or not set(requested).issubset({job.id for job in jobs}):
        raise HTTPException(404, '所选分析记录不存在或不属于本次检查')
    affected = affected_job_ids(jobs, requested)
    selected = [job for job in jobs if job.id in affected and job.status != DELETED]
    roots = _run_roots(jobs)
    from app.modules.patients.dashboard import current_chain
    chain = current_chain(exam, list(reversed(jobs)))
    resets_report = bool({job.id for job in selected} & {job.id for job in chain.values()})
    report_filter = Report.job_id.in_(affected)
    if resets_report:
        # The editor prefers examination-level reports (job_id=NULL). They also
        # become invalid when the current analysis chain is removed.
        report_filter = or_(report_filter, and_(Report.examination_id == exam.id, Report.job_id.is_(None)))
    statement = select(Report).where(report_filter).order_by(Report.id)
    reports = list(db.scalars(statement.with_for_update().execution_options(populate_existing=True) if lock else statement))
    reasons = []
    if any(job.status in ACTIVE for job in jobs):
        reasons.append('本次检查仍有分析任务执行中，请等待结束或取消后再删除')
    if (exam.workflow or {}).get('archived_report_id'):
        reasons.append('检查已归档，不能删除分析记录')
    token = _digest([exam.id, requested, exam.workflow, [[job.id, job.status, job.output_path, job.volume_id,
        job.input_snapshot, job.result] for job in jobs], [[report.id, report.status, report.revision, report.updated_at] for report in reports]])
    return exam, selected, reports, {'already_deleted': not selected, 'job_id': requested[0],
        'job_ids': requested, 'revision': token, 'analysis_count': len({roots[job.id] for job in selected}),
        'jobs': [{'id': job.id, 'job_no': job.job_no, 'phase': (job.input_snapshot or {}).get('phase', ''),
            'status': job.status, 'is_selected': job.id in requested} for job in selected],
        'reports': [{'id': report.id, 'status': report.status} for report in reports],
        'resets_report': resets_report,
        'blocked': bool(reasons), 'reasons': reasons,
        'cleanup_pending': any((job.result or {}).get('deletion', {}).get('cleanup_pending') for job in jobs if job.id in affected)}


def deletion_plan(db, job_id, *, lock=False):
    original = db.get(AnalysisJob, job_id)
    if original is None:
        raise HTTPException(404, '分析记录不存在')
    return deletion_plan_many(db, original.examination_id, [job_id], lock=lock)


def _has_link(path: Path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, 'st_file_attributes', 0) & 0x400)


def job_directories(job, exam):
    """Resolve and verify lexical ownership before any recursive removal."""
    directory = (job.input_snapshot or {}).get('run_dir') or job.job_no
    if not re.fullmatch(r'(?:JOB|EDIT)-[A-Za-z0-9-]{1,60}', directory):
        raise ValueError('Invalid analysis directory name')
    configured = storage.resolve_volume(job.volume_id)
    if not configured.is_absolute():
        raise ValueError('Storage volume must be absolute')
    volume = configured.resolve()
    bases = [volume / f'PT{exam.patient_id:04d}' / f'{exam.exam_date:%Y-%m-%d}_EX{exam.id:04d}',
        volume / f'PT{exam.patient_id}' / f'EX{exam.id}']
    candidates = [base / 'analysis' / directory for base in bases]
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
        # 单 JOB 格式中 output_path 就是 JOB 根目录本身；旧格式指向其 attempt 子目录。
        if not any(output.is_relative_to(candidate) for candidate in candidates):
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
    live = db.execute(select(AnalysisJob.volume_id, AnalysisJob.job_no, AnalysisJob.input_snapshot['run_dir'])
        .where(AnalysisJob.examination_id == exam.id, AnalysisJob.status != DELETED)).all()
    shared = {(volume_id, run_dir or job_no) for volume_id, job_no, run_dir in live}
    for job in jobs:
        info = deepcopy((job.result or {}).get('deletion', {}))
        if job.status != DELETED or not info.get('cleanup_pending'):
            continue
        try:
            paths = job_directories(job, exam)
            run_dir = (job.input_snapshot or {}).get('run_dir') or job.job_no
            if (job.volume_id, run_dir) not in shared:
                for path in paths:
                    _clean_directory(path)
            info.update(cleanup_pending=False, cleaned_at=now().isoformat())
        except (OSError, ValueError, RuntimeError, storage.StorageError):
            pending.append(job.id)
        job.result = {**(job.result or {}), 'deletion': info}
    db.commit()
    return pending


def delete_analyses(db, request, user, examination_id, job_ids, revision):
    exam, jobs, reports, plan = deletion_plan_many(db, examination_id, job_ids, lock=True)
    if plan['already_deleted']:
        all_jobs = list(db.scalars(select(AnalysisJob).where(AnalysisJob.examination_id == exam.id).with_for_update()))
        affected = affected_job_ids(all_jobs, job_ids)
        deleted = [job for job in all_jobs if job.id in affected and job.status == DELETED]
        pending = cleanup_deleted(db, exam, deleted)
        return {'deleted': True, 'already_deleted': True, 'job_ids': [job.id for job in deleted], 'cleanup_pending': pending}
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
    if plan['resets_report']:
        workflow = deepcopy(exam.workflow or {})
        # Keep a monotonic edit token even while no report exists. A stale page
        # must not be able to recreate deleted content with revision zero.
        revision = max([workflow.get('report_reset', {}).get('revision', 0),
                        *(report.revision for report in reports)]) + 1
        workflow.pop('detection', None)
        workflow['report_reset'] = {'revision': revision, 'at': timestamp, 'by': user.id}
        exam.workflow = workflow
    elif (exam.workflow or {}).get('detection', {}).get('report_id') in {report.id for report in reports}:
        workflow = deepcopy(exam.workflow)
        workflow.pop('detection', None)
        exam.workflow = workflow
    for report in reports:
        db.delete(report)
    for job in jobs:
        previous = job.result or {}
        job.result = {'phase': previous.get('phase') or job.input_snapshot.get('phase'),
            'analysis_run_id': previous.get('analysis_run_id'), 'edited_from_job_id': previous.get('edited_from_job_id'),
            'deletion': {'batch_root_job_id': plan['job_id'], 'selected_job_ids': sorted(set(job_ids)),
                'deleted_at': timestamp, 'deleted_by': user.id, 'previous_status': job.status, 'cleanup_pending': True}}
        job.status, job.stage, job.run_token, job.lease_expires_at = DELETED, '已删除', '', None
    audit(db, request, user, '批量删除分析记录', exam.exam_number,
        f"删除 {plan['analysis_count']} 次分析 / {len(jobs)} 个版本；关联报告 {len(reports)} 份；重置当前报告 {plan['resets_report']}；保留原始影像")
    db.commit()
    pending = cleanup_deleted(db, exam, jobs)
    if pending:
        audit(db, request, user, '分析文件待清理', exam.exam_number, f'记录 ID：{pending}')
        db.commit()
    return {'deleted': True, 'already_deleted': False, 'job_ids': [job.id for job in jobs], 'cleanup_pending': pending}


def delete_analysis(db, request, user, job_id, revision):
    original = db.get(AnalysisJob, job_id)
    if original is None:
        raise HTTPException(404, '分析记录不存在')
    return delete_analyses(db, request, user, original.examination_id, [job_id], revision)
