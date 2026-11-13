"""Reviewed inputs, stage gates and unified examination state."""
import secrets
from copy import deepcopy
from typing import Literal
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.core.security import require_roles, db_session, audit
from app.models import Examination, Patient, ImagingSeries, ImagingStudy, AnalysisJob, Report, now
from . import service, providers, tasks
from .schemas import AnalysisInput, SliceRange, ClinicalInput
from .api import job_view
from app.modules.imaging.importing import clear_classification_notice
from app.modules.imaging.review import review_issue

router = APIRouter(tags=['检查流程'])
clinical = require_roles('doctor', 'admin')
PHASES = ('segmentation', 'alignment', 'prediction')


def examination(db, eid, lock=False):
    exam = db.scalar(select(Examination).where(Examination.id == eid).with_for_update()) if lock else db.get(Examination, eid)
    if exam is None:
        raise HTTPException(404, '检查不存在')
    return exam


def choices(db, exam):
    readiness = service.input_readiness(db, exam.id)
    return readiness['series'], readiness['selected_series'], readiness['problems']


def current_jobs(db, exam):
    revision = (exam.workflow or {}).get('revision', 0)
    jobs = db.scalars(select(AnalysisJob).where(AnalysisJob.examination_id == exam.id).order_by(AnalysisJob.id.desc())).all()
    chain, parent = {}, None
    for phase in PHASES:
        job = next((j for j in jobs if j.input_snapshot.get('phase') == phase
            and j.input_snapshot.get('workflow_revision') == revision
            and j.input_snapshot.get('parent_job_id') == parent), None)
        # Retain deletion tombstones in this lookup: removing the latest version
        # must not silently promote an older result with the same parent.
        if job is None or job.status == 'deleted':
            break
        chain[phase] = job
        parent = job.id
    return chain, [job for job in jobs if job.status != 'deleted']


def state(db, exam):
    readiness = service.input_readiness(db, exam.id)
    rows, selected, problems = readiness['series'], readiness['selected_series'], readiness['problems']
    chain, jobs = current_jobs(db, exam)
    prediction = chain.get('prediction')
    report = db.scalar(select(Report).where(Report.job_id == prediction.id)) if prediction else None
    confirmed = prediction is not None and prediction.result.get('review_status') == 'confirmed'
    workflow = exam.workflow or {}
    archived = bool(report and report.status == 'confirmed' and workflow.get('archived_report_id') == report.id and confirmed and not problems)
    label = '待导入' if not rows else '待核查' if problems else '待分析'
    if chain:
        label = '分析中' if any(j.status in service.ACTIVE for j in chain.values()) else '分析失败' if any(j.status == 'failed' for j in chain.values()) else '待确认分析结果'
    if confirmed:
        label = '待报告确认'
    if report and report.status == 'confirmed' and confirmed:
        label = '待归档'
    if archived:
        label = '已归档'
    if problems:
        label = '待核查' if rows else '待导入'
    patient = db.get(Patient, exam.patient_id)
    return {'exam_number': exam.exam_number, 'patient_name': patient.name, 'patient_id': exam.patient_id,
        'status_label': label, 'series': rows, 'selected_series': selected, 'problems': problems,
        'images_reviewed': readiness['images_reviewed'], 'analysis_enabled': readiness['analysis_enabled'],
        'images_pending': readiness['images_pending'], 'active_imports': readiness['active_imports'],
        'clinical': workflow.get('clinical', {}), 'archived': archived,
        'model_stages': [], 'stages': {k: job_view(v) for k,v in chain.items()},
        'jobs': [job_view(j) for j in jobs[:20]],
        'report': {'id': report.id, 'status': report.status, 'summary': report.summary, 'risk_level': report.risk_level} if report else None,
        'cards': [{'key':'images','title':'影像导入与核查','status':'已核查' if not problems else label if label in ['待导入','待核查'] else '待核查','enabled':True},
            {'key':'analysis','title':'影像分析','status':'已确认' if confirmed else label if chain else '待分析','enabled':not problems},
            {'key':'report','title':'诊断报告','status':'已确认' if report and report.status=='confirmed' else '待确认' if confirmed else '待生成','enabled':confirmed and not problems},
            {'key':'archive','title':'归档','status':'已归档' if archived else '待归档','enabled':bool(report and report.status=='confirmed' and confirmed and not problems)}]}


@router.get('/examinations/{eid}/workflow')
def get_workflow(eid:int, request:Request, user=Depends(clinical), db:Session=Depends(db_session)):
    result=state(db, examination(db,eid))
    result['model_stages']=[s for s in providers.catalog(request.app.state.settings) if s['id'] in PHASES]
    # 模型限制按 provider 隔离，后续替换对齐模型无需修改导入流程。
    for stage in result['model_stages']:
        for option in stage['options']:
            problem = provider_input_problem(db, result['selected_series'], option['id'])
            if problem:
                option['ready'] = False
                option['problems'].append(problem)
    return result


def provider_input_problem(db, selected: dict, provider_id: str) -> str:
    from app.modules.imaging.storage import model_input_metadata
    spec = next((options[provider_id] for options in providers.REGISTRY.values() if provider_id in options), None)
    for kind, allowed in (spec.nifti_intensities.items() if spec else []):
        row = db.get(ImagingSeries, selected.get(kind)) if selected.get(kind) else None
        if row and row.file_format == 'nifti' and model_input_metadata(row).get('intensity', {}).get('space') not in allowed:
            return f'请在序列核查中设置 {kind.upper()} NIfTI 的强度单位及换算参数'
    return ''


@router.post('/examinations/{eid}/workflow/confirm-series')
def confirm_all(eid:int, request:Request, user=Depends(clinical), db:Session=Depends(db_session)):
    exam=examination(db,eid,True)
    service.ensure_analysis_idle(db,eid)
    if (exam.workflow or {}).get('archived_report_id'):
        raise HTTPException(409,'检查已归档')
    rows=db.scalars(select(ImagingSeries).join(ImagingStudy).where(ImagingStudy.examination_id==eid)).all()
    if not rows:
        raise HTTPException(409, '暂无可核查序列，请先完成影像导入')
    count=0
    items=[]
    for row in rows:
        issue = review_issue(row)
        status = 'blocked' if issue else 'already_confirmed' if row.review_status == 'confirmed' else 'confirmed'
        if status == 'confirmed':
            row.review_status='confirmed'; count+=1
            clear_classification_notice(row)
        items.append({'series_id': row.id, 'status': status, 'reason': issue})
    if count:
        exam.workflow={**(exam.workflow or {}),'revision':(exam.workflow or {}).get('revision',0)+1}
    audit(db,request,user,'一键核查',exam.exam_number,f'确认 {count} 个序列')
    db.commit()
    return {'confirmed':count, 'already_confirmed':sum(item['status']=='already_confirmed' for item in items),
        'skipped':sum(item['status']=='blocked' for item in items), 'items':items}


class StageInput(BaseModel):
    model_config=ConfigDict(extra='forbid')
    phase: Literal['segmentation','alignment','prediction']
    provider_id: str=Field(min_length=1,max_length=100)
    clinical: ClinicalInput | None=None
    mri_range: SliceRange | None=None
    ct_range: SliceRange | None=None


@router.post('/examinations/{eid}/analysis/stages',status_code=201)
def start_stage(eid:int,payload:StageInput,request:Request,user=Depends(clinical),db:Session=Depends(db_session)):
    exam=examination(db,eid,True)
    service.ensure_analysis_idle(db,eid)
    if (exam.workflow or {}).get('archived_report_id'):
        raise HTTPException(409,'检查已归档')
    rows,selected,problems=choices(db,exam)
    if problems:
        raise HTTPException(409,'；'.join(problems))
    settings=request.app.state.settings
    spec=providers.REGISTRY[payload.phase].get(payload.provider_id)
    if spec is None:
        raise HTTPException(422,'未登记的模型')
    input_problem = provider_input_problem(db, selected, payload.provider_id)
    if input_problem:
        raise HTTPException(422, input_problem)
    problems=providers.availability(settings,spec)
    if problems:
        raise HTTPException(503,'；'.join(problems))
    chain,_=current_jobs(db,exam)
    parent=None
    if payload.phase=='segmentation':
        if payload.clinical is None:
            raise HTTPException(422, '请先填写 PSA 和 f/tPSA，再开始分析')
        clinical_data=payload.clinical.model_dump()
        exam.workflow={**(exam.workflow or {}), 'clinical':clinical_data}
        inputs=AnalysisInput(patient_id=exam.patient_id,examination_id=eid,
            **{f'{k}_series_id':v for k,v in selected.items()},clinical=clinical_data)
        _,snapshot=service.validate_submission(db,inputs)
    else:
        parent=chain.get(PHASES[PHASES.index(payload.phase)-1])
        if parent is None or parent.status!='succeeded' or parent.result.get('review_status')!='confirmed':
            raise HTTPException(409,'请先查看并确认上一步结果')
        from app.modules.imaging.spatial import CONTRACT_VERSION, validate_range
        snapshot=deepcopy(parent.input_snapshot)
        if payload.phase == 'alignment':
            if payload.mri_range is None or payload.ct_range is None:
                raise HTTPException(422, '请在影像中选择 MRI 和 CT 的对齐范围')
            from app.modules.imaging.storage import model_input_metadata
            from .artifacts import sha256
            from app.core import storage
            # Older full-volume segmentations remain usable after their exact
            # original input and geometry have been revalidated.
            for kind, old in snapshot.get('series', {}).items():
                row = db.get(ImagingSeries, old['series_id'])
                if row is None or row.id != selected.get(kind) or sha256(storage.absolute_path(row.volume_id, row.nifti_path)) != old['sha256']:
                    raise HTTPException(409, '分割对应的原始影像已变化，请重新分割')
                old['model_input_metadata'] = model_input_metadata(row)
            snapshot['spatial_contract'] = CONTRACT_VERSION
            for kind, key, chosen in [('t2w', 'mri_range', payload.mri_range), ('ct', 'ct_range', payload.ct_range)]:
                try:
                    geometry = snapshot['series'][kind]['model_input_metadata']['geometry']
                    snapshot.setdefault('range_geometry', {})[key] = validate_range(chosen.model_dump(), geometry)
                except (ValueError, KeyError) as error:
                    raise HTTPException(422, f'{kind.upper()} 对齐范围无效，请重新看图选择：{error}') from error
                snapshot[key] = chosen.model_dump()
    if payload.phase == 'prediction':
        if parent.input_snapshot.get('spatial_contract') != CONTRACT_VERSION:
            raise HTTPException(409, '该对齐结果使用旧空间规则，请重新对齐并确认后再进行风险预测')
        if payload.clinical is None:
            raise HTTPException(422, '请填写 PSA 和 f/tPSA 后开始风险预测')
        values=payload.clinical.model_dump()
        snapshot['clinical']={**values, 'age':db.get(Patient, exam.patient_id).age}
        exam.workflow={**(exam.workflow or {}), 'clinical':values}
    snapshot.update(phase=payload.phase,parent_job_id=parent.id if parent else None,workflow_revision=(exam.workflow or {}).get('revision',0))
    identity=providers.snapshot(settings,{payload.phase:payload.provider_id})
    if parent:
        for phase in PHASES[:PHASES.index(payload.phase)]:
            identity[phase]=parent.provider_snapshot[phase]
        if payload.phase != 'alignment':
            identity['localization']=parent.provider_snapshot['localization']
    job=AnalysisJob(job_no=f'JOB-{now():%Y%m%d}-{secrets.token_hex(6).upper()}',patient_id=exam.patient_id,
        examination_id=eid,modality='MRI + CT + PET',created_by=user.id,input_snapshot=snapshot,provider_snapshot=identity,result={},volume_id='v01')
    db.add(job);audit(db,request,user,'启动分步分析',exam.exam_number,payload.phase);db.commit()
    try:
        sent=tasks.dispatch(job.id);db.refresh(job);job.celery_task_id=sent.id or '';db.commit()
    except Exception:
        db.rollback();db.refresh(job)
        if job.status=='queued':
            job.status='failed';job.error='任务队列不可用';db.commit()
        raise HTTPException(503,'任务未能入队') from None
    return job_view(job)


@router.post('/analysis-jobs/{job_id}/confirm')
def confirm_stage(job_id:int,request:Request,user=Depends(clinical),db:Session=Depends(db_session)):
    job=db.get(AnalysisJob,job_id)
    if job is None: raise HTTPException(404,'任务不存在')
    exam=examination(db,job.examination_id,True)
    service.ensure_analysis_idle(db,exam.id)
    chain,_=current_jobs(db,exam)
    if job not in chain.values() or job.status!='succeeded' or choices(db,exam)[2]:
        raise HTTPException(409,'该结果已过期或未完成，请使用当前流程结果')
    from app.modules.reading.revisions import validate_revision_for_confirmation
    validate_revision_for_confirmation(job)
    job.result={**job.result,'review_status':'confirmed','confirmed_by':user.id,'confirmed_at':now().isoformat()}
    audit(db,request,user,'确认分析结果',job.job_no)
    db.commit();return job_view(job)


class ReportInput(BaseModel):
    summary: str=Field(min_length=1,max_length=20000)
    risk_level: Literal['low','medium','high','unknown']='unknown'


@router.post('/examinations/{eid}/workflow/report')
def confirm_report(eid:int,payload:ReportInput,request:Request,user=Depends(clinical),db:Session=Depends(db_session)):
    exam=examination(db,eid,True);service.ensure_analysis_idle(db,eid)
    info=state(db,exam)
    if not info['cards'][2]['enabled'] or info['archived']:
        raise HTTPException(409,'当前报告不可确认')
    report=db.get(Report,info['report']['id'])
    report.summary=payload.summary;report.risk_level=payload.risk_level;report.status='confirmed';report.updated_at=now()
    audit(db,request,user,'确认诊断报告',exam.exam_number);db.commit();return state(db,exam)


@router.post('/examinations/{eid}/workflow/archive')
def archive(eid:int,request:Request,user=Depends(clinical),db:Session=Depends(db_session)):
    exam=examination(db,eid,True);service.ensure_analysis_idle(db,eid);info=state(db,exam)
    if not info['cards'][3]['enabled']: raise HTTPException(409,'请先确认诊断报告')
    exam.workflow={**(exam.workflow or {}),'archived_report_id':info['report']['id'],'archived_at':now().isoformat(),'archived_by':user.id}
    audit(db,request,user,'归档检查',exam.exam_number);db.commit();return state(db,exam)
