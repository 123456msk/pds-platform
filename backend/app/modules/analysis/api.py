"""HTTP contracts for real analysis jobs and authenticated artifact downloads."""
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.core import storage
from app.core.security import audit, db_session, require_roles
from app.models import AnalysisJob, Examination, Report, now
from . import service

router = APIRouter(tags=['AI 分析'])
clinical = require_roles('doctor', 'admin')


def job_view(job: AnalysisJob, *, refresh_mri_position=False) -> dict:
    from app.modules.imaging.spatial import CONTRACT_VERSION
    value = {key: getattr(job, key) for key in ['id', 'job_no', 'patient_id', 'examination_id', 'modality',
        'status', 'progress', 'stage', 'attempts', 'error', 'created_at', 'started_at', 'finished_at',
        'provider_snapshot', 'result']}
    value['phase'] = job.input_snapshot.get('phase', '')
    if refresh_mri_position and value['phase'] == 'segmentation' and job.status == 'succeeded':
        from nibabel.filebasedimages import ImageFileError
        from app.modules.reading.api import artifact_path
        from .contracts import AnalysisError
        from .prostate_location import saved_mri_localization, uses_legacy_mri_location

        result = job.result or {}
        if uses_legacy_mri_location(result.get('mri_localization')):
            try:
                source = result['segmentation']
                position = saved_mri_localization(artifact_path(job, source['image']),
                    artifact_path(job, source['masks']['wg']), source['series_id'])
            except (HTTPException, storage.StorageError, AnalysisError, ImageFileError, OSError, KeyError, ValueError):
                position = None
            value['result'] = {**result, 'mri_localization': position}
    from .execution import public_execution
    value['execution'] = public_execution(job)
    value['spatial_contract'] = job.input_snapshot.get('spatial_contract', '')
    value['spatial_compatible'] = value['spatial_contract'] == CONTRACT_VERSION
    value['ranges'] = {key: None if value['phase'] == 'segmentation' else job.input_snapshot.get(key)
        for key in ('mri_range', 'ct_range')}
    # Display the provider's actual output range (future localization models may adjust it).
    for kind in ('mri', 'ct'):
        actual = (job.result or {}).get('ranges', {}).get(kind)
        if value['phase'] != 'segmentation' and isinstance(actual, (list, tuple)) and len(actual) == 2:
            key = f'{kind}_range'
            value['ranges'][key] = {**(value['ranges'].get(key) or {}), 'start': actual[0], 'end': actual[1]}
    # Derive display ordinals from this task's own immutable input geometry.
    # A later upload/classification must never reinterpret a historical ROI.
    from app.modules.imaging.spatial import validate_range
    for kind, key in [('t2w', 'mri_range'), ('ct', 'ct_range')]:
        chosen = value['ranges'].get(key)
        geometry = (job.input_snapshot.get('series', {}).get(kind, {}).get('model_input_metadata') or {}).get('geometry')
        if chosen and geometry:
            try:
                checked = validate_range(chosen, geometry, require_grid=False)
                value['ranges'][key] = {**chosen, **{field: checked[field] for field in
                    ('axis', 'grid_id', 'head_to_foot_range', 'boundary_z_mm')}}
            except (KeyError, TypeError, ValueError):
                # Unverifiable legacy results remain viewable without invented labels.
                pass
    return value


@router.get('/examinations/{examination_id}/analysis/status')
def execution_status(examination_id: int, user=Depends(clinical), db: Session = Depends(db_session)):
    from .execution import public_execution
    rows = db.scalars(select(AnalysisJob).where(AnalysisJob.examination_id == examination_id,
        AnalysisJob.status != 'deleted').order_by(AnalysisJob.id.desc()).limit(100))
    return {'jobs': [{'id': row.id, 'status': row.status, 'stage': row.stage, 'progress': row.progress,
        'error': row.error, 'execution': public_execution(row)} for row in rows]}


@router.get('/analysis-jobs')
def list_jobs(examination_id: int | None = Query(None, gt=0), patient_id: int | None = Query(None, gt=0),
    status: str = Query('', pattern='^(queued|running|succeeded|failed|canceled)?$'), user=Depends(clinical), db: Session = Depends(db_session)):
    query = select(AnalysisJob).where(AnalysisJob.status != 'deleted')
    if examination_id:
        query = query.where(AnalysisJob.examination_id == examination_id)
    if patient_id:
        query = query.where(AnalysisJob.patient_id == patient_id)
    if status:
        query = query.where(AnalysisJob.status == status)
    rows = db.scalars(query.order_by(AnalysisJob.id.desc()).limit(100)).all()
    return {'items': [job_view(job) for job in rows]}


def get_record(db: Session, job_id: int, lock=False):
    statement = select(AnalysisJob).where(AnalysisJob.id == job_id)
    job = db.scalar(statement.with_for_update() if lock else statement)
    if job is None or job.status == 'deleted':
        raise HTTPException(404, '分析任务不存在')
    return job


class AnalysisDeleteInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    revision: str = Field(max_length=64)


@router.get('/analysis-jobs/{job_id}/deletion')
def preview_deletion(job_id: int, user=Depends(clinical), db: Session = Depends(db_session)):
    from .deletion import deletion_plan
    return deletion_plan(db, job_id)[3]


@router.delete('/analysis-jobs/{job_id}')
def delete_job(job_id: int, payload: AnalysisDeleteInput, request: Request,
    user=Depends(clinical), db: Session = Depends(db_session)):
    from .deletion import delete_analysis
    return delete_analysis(db, request, user, job_id, payload.revision)


class AnalysisBatchDeleteInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    job_ids: list[int] = Field(min_length=1, max_length=100)
    revision: str = Field(default='', max_length=64)


@router.post('/examinations/{examination_id}/analysis/deletions/preview')
def preview_batch_deletion(examination_id: int, payload: AnalysisBatchDeleteInput,
    user=Depends(clinical), db: Session = Depends(db_session)):
    from .deletion import deletion_plan_many
    return deletion_plan_many(db, examination_id, payload.job_ids)[3]


@router.post('/examinations/{examination_id}/analysis/deletions/batch')
def delete_batch(examination_id: int, payload: AnalysisBatchDeleteInput, request: Request,
    user=Depends(clinical), db: Session = Depends(db_session)):
    from .deletion import delete_analyses
    return delete_analyses(db, request, user, examination_id, payload.job_ids, payload.revision)


@router.get('/examinations/{examination_id}/analysis/deletions')
def deletion_cleanup_status(examination_id: int, user=Depends(clinical), db: Session = Depends(db_session)):
    if db.get(Examination, examination_id) is None:
        raise HTTPException(404, '检查不存在')
    jobs = db.scalars(select(AnalysisJob).where(AnalysisJob.examination_id == examination_id, AnalysisJob.status == 'deleted'))
    return {'pending': [{'id': job.id, 'job_no': job.job_no} for job in jobs
        if (job.result or {}).get('deletion', {}).get('cleanup_pending')]}


@router.post('/examinations/{examination_id}/analysis/deletions/cleanup')
def retry_deletion_cleanup(examination_id: int, request: Request, user=Depends(clinical), db: Session = Depends(db_session)):
    from .deletion import cleanup_deleted
    exam = db.scalar(select(Examination).where(Examination.id == examination_id).with_for_update())
    if exam is None:
        raise HTTPException(404, '检查不存在')
    jobs = list(db.scalars(select(AnalysisJob).where(AnalysisJob.examination_id == examination_id,
        AnalysisJob.status == 'deleted').with_for_update()))
    pending = cleanup_deleted(db, exam, jobs)
    audit(db, request, user, '重试分析文件清理', exam.exam_number, f'剩余 {len(pending)} 条')
    db.commit()
    return {'cleanup_pending': pending}


@router.get('/analysis-jobs/{job_id}')
def get_job(job_id: int, user=Depends(clinical), db: Session = Depends(db_session)):
    job = get_record(db, job_id)
    report = db.scalar(select(Report).where(Report.job_id == job.id))
    return {**job_view(job), 'report_id': report.id if report else None}


@router.post('/analysis-jobs/{job_id}/cancel')
def cancel_job(job_id: int, request: Request, user=Depends(clinical), db: Session = Depends(db_session)):
    job = get_record(db, job_id, lock=True)
    if job.status not in service.ACTIVE:
        raise HTTPException(409, '任务已结束，无法取消')
    job.status, job.stage, job.finished_at, job.lease_expires_at = 'canceled', '已取消', now(), None
    audit(db, request, user, '取消分析任务', job.job_no)
    db.commit()
    # The running provider checks the database and stops its own model process.
    return job_view(job)


@router.get('/analysis-jobs/{job_id}/artifacts/{artifact_id}')
def download_artifact(job_id: int, artifact_id: str, request: Request, user=Depends(clinical), db: Session = Depends(db_session)):
    job = get_record(db, job_id)
    artifact = next((item for item in (job.result or {}).get('artifacts', []) if item['id'] == artifact_id), None)
    if not artifact or not job.output_path:
        raise HTTPException(404, '分析产物不存在')
    root = storage.absolute_path(job.volume_id, job.output_path)
    path = (root / artifact['path']).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise HTTPException(404, '分析产物文件不存在')
    from app.modules.reading.streaming import slice_response
    return slice_response(path, request) or FileResponse(path, filename=artifact['filename'], media_type='application/octet-stream')
