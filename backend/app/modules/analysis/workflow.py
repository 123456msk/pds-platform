"""Reviewed inputs, stage gates and unified examination state."""
import secrets
from copy import deepcopy
from decimal import Decimal
from typing import Literal
from types import SimpleNamespace
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.core.security import require_roles, db_session, audit
from app.models import Examination, ImagingSeries, ImagingStudy, ImportJob, AnalysisJob, Report, now
from app.modules.patients.dashboard import prediction_age_current
from . import service, providers, tasks
from .schemas import AnalysisInput, SliceRange, ClinicalInput
from .api import job_view
from .one_click import FlowModels, start as start_flow, visible_flow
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


def centroid_pet_reference_problem(rows, selected, alignment=None):
    if (alignment and alignment.status == 'succeeded'
            and alignment.result.get('pet_alignment_status', 'aligned') == 'aligned'
            and any(item.get('kind') == 'pet' for item in alignment.result.get('alignment') or [])):
        return ''
    ids = {selected.get('ct'), selected.get('pet')}
    if None in ids:
        return ''
    references = [(row.get('geometry') or {}).get('reference_id') for row in rows if row['id'] in ids]
    if len(references) == 2 and (not references[0] or references[0] != references[1]):
        return 'CT 与 PET 缺少已核验的共同坐标系。一键分析需要 PET 掩膜，请使用同次检查、带共同坐标系的 PET/CT DICOM。仍可分步进行前列腺分割和 MRI→CT 对齐。'
    return ''


def _workflow_jobs(db, examination_id):
    # DICOM snapshots contain every source instance. The workflow uses only
    # stage ancestry and range geometry, not the multi-megabyte input archive.
    snapshot_keys = ('phase', 'workflow_revision', 'clinical_revision', 'clinical', 'clinical_defaulted', 'parent_job_id', 'parent_mask_revision',
                     'historical_import', 'spatial_contract', 'mri_range', 'ct_range', 'dwi_series_id', 'adc_series_id')
    names = ('id', 'job_no', 'patient_id', 'examination_id', 'modality', 'status', 'progress', 'volume_id', 'output_path',
             'stage', 'attempts', 'error', 'created_at', 'started_at', 'finished_at', 'provider_snapshot', 'result')
    statement = select(*(getattr(AnalysisJob, name) for name in names),
        *(AnalysisJob.input_snapshot[key].label('snapshot_' + key) for key in snapshot_keys),
        *(AnalysisJob.input_snapshot['series'][kind]['model_input_metadata']['geometry'].label(kind + '_geometry')
          for kind in ('t2w', 'ct'))).where(AnalysisJob.examination_id == examination_id).order_by(AnalysisJob.id.desc())
    jobs = []
    for record in db.execute(statement).mappings():
        data = dict(record)
        snapshot = {key: value for key in snapshot_keys if (value := data.pop('snapshot_' + key)) is not None}
        snapshot['series'] = {kind: {'model_input_metadata': {'geometry': data.pop(kind + '_geometry')}}
                              for kind in ('t2w', 'ct')}
        jobs.append(SimpleNamespace(**data, input_snapshot=snapshot))
    return jobs


def current_jobs(db, exam, *, summaries=False):
    from app.modules.patients.dashboard import current_chain
    jobs = (_workflow_jobs(db, exam.id) if summaries else db.scalars(select(AnalysisJob)
        .where(AnalysisJob.examination_id == exam.id).order_by(AnalysisJob.id.desc())).all())
    return current_chain(exam, jobs), [job for job in jobs if job.status != 'deleted']


def analysis_history(jobs):
    """One visible record per execution, with the newest manual revision."""
    by_id = {job.id: job for job in jobs}
    seen, records = set(), []
    for job in jobs:
        root, visited = job, set()
        while (root.result or {}).get('edited_from_job_id') and root.id not in visited:
            visited.add(root.id)
            parent = by_id.get(root.result['edited_from_job_id'])
            if parent is None:
                break
            root = parent
        run_id = (job.result or {}).get('analysis_run_id') or root.id
        if run_id in seen:
            continue
        seen.add(run_id)
        record = job_view(job)
        record['created_at'] = root.created_at.isoformat() if root.created_at else record.get('created_at')
        record['result'] = {**record['result'], 'analysis_run_id': run_id}
        records.append(record)
        if len(records) == 20:
            break
    return records


def stage_states(exam, chain, jobs):
    """Describe invalidated downstream results without altering their historical snapshots."""
    clinical_revision = (exam.workflow or {}).get('clinical_revision', 0)
    result = {}
    for index, phase in enumerate(PHASES):
        current = chain.get(phase)
        previous = next((job for job in jobs if (job.input_snapshot or {}).get('phase') == phase), None)
        if current is not None:
            reason = ''
            if (previous and previous.id > current.id and previous.status in {'failed', 'canceled'}
                    and previous.input_snapshot.get('workflow_revision') == current.input_snapshot.get('workflow_revision')
                    and previous.input_snapshot.get('clinical_revision', 0) == current.input_snapshot.get('clinical_revision', 0)
                    and (phase != 'prediction' or prediction_age_current(exam, previous.input_snapshot))
                    and previous.input_snapshot.get('parent_job_id') == current.input_snapshot.get('parent_job_id')
                    and (previous.input_snapshot.get('parent_mask_revision') or '') == (current.input_snapshot.get('parent_mask_revision') or '')):
                reason = '最近一次重跑失败，仍可使用上一版结果' if previous.status == 'failed' else '重跑已取消，仍可使用上一版结果'
            result[phase] = {'status': current.status, 'job_id': current.id, 'reason': reason}
        elif previous is not None:
            reason = '前置结果或输入影像已更新，需重新执行'
            if phase == 'prediction':
                clinical_changed = (previous.input_snapshot.get('clinical_revision', 0) != clinical_revision
                                    or not prediction_age_current(exam, previous.input_snapshot))
                reason = ('资料已更新，需重新评估' if clinical_changed
                          else '前置结果或输入影像已更新，需重新评估')
            result[phase] = {'status': 'needs_rerun', 'previous_job_id': previous.id,
                'reason': reason}
        else:
            result[phase] = {'status': 'not_started', 'reason': '等待上一步完成' if index else ''}
    return result


def examination_modalities(registered, series):
    reviewed = {row['modality'] for row in series if row['review_status'] == 'confirmed'}
    kinds = reviewed or set(registered or [])
    has_ct = bool(kinds & {'CT', 'PSMA PET/CT'})
    has_pet = bool(kinds & {'PET', 'PSMA PET', 'PSMA PET/CT'})
    labels = []
    if has_pet:
        labels.append('PSMA PET/CT' if has_ct else 'PSMA PET')
    elif has_ct:
        labels.append('CT')
    if kinds & {'MRI', 'T2WI', 'DWI', 'ADC'}:
        labels.append('MRI')
    return labels


def state(db, exam):
    readiness = service.input_readiness(db, exam.id)
    rows, selected, problems = readiness['series'], readiness['selected_series'], readiness['problems']
    chain, jobs = current_jobs(db, exam, summaries=True)
    workflow = exam.workflow or {}
    stages_info = stage_states(exam, chain, jobs)
    history = analysis_history(jobs)
    current_ids = {job.id for job in chain.values()}
    for item in history:
        item['is_current'] = item['id'] in current_ids
        phase = item.get('phase')
        item['stale_reason'] = '' if item['is_current'] else stages_info.get(phase, {}).get('reason') or '已有更新版本，此记录仅供历史查看'
    prediction = chain.get('prediction')
    from app.modules.reports.editor import current_report
    report = current_report(db, exam, prediction)
    prediction_complete = prediction is not None and prediction.status == 'succeeded'
    report_ready = bool(report and not readiness['active_imports'] and not any(job.status in service.ACTIVE for job in jobs)
                        and (report.job_id is None or bool((report.document or {}).get('finalized')) or (prediction_complete and not problems)))
    from app.modules.reports.ai_draft import report_evidence_current
    evidence_current = report_evidence_current(db, exam, report, chain=chain)
    report_ready = report_ready and evidence_current
    archived = bool(report and report.status == 'confirmed' and workflow.get('archived_report_id') == report.id and report_ready)
    label = '待导入' if not rows else '待核查' if problems else '待分析'
    if prediction_complete:
        label = '待完成报告'
    elif any(job.status in service.ACTIVE for job in chain.values()):
        label = '分析中'
    elif any(job.status == 'failed' for job in chain.values()):
        label = '分析失败'
    elif stages_info['alignment']['status'] == 'succeeded':
        label = '待风险评估' if chain['alignment'].result.get('pet_alignment_status', 'aligned') == 'aligned' else 'PET 掩膜待映射'
    elif stages_info['segmentation']['status'] == 'succeeded':
        label = '待对齐'
    if report and report.status == 'confirmed' and report_ready:
        label = '待归档'
    if archived:
        label = '已归档'
    if problems and not archived:
        label = '待核查' if rows else '待导入'
    patient = exam.patient
    return {'exam_number': exam.exam_number, 'exam_date': exam.exam_date.isoformat(),
        'exam_modalities': examination_modalities(exam.modalities, rows),
        'patient_name': patient.name, 'patient_id': exam.patient_id, 'patient_sex': patient.sex,
        'status_label': label, 'series': rows, 'selected_series': selected, 'problems': problems,
        'images_reviewed': readiness['images_reviewed'], 'analysis_enabled': readiness['analysis_enabled'],
        'images_pending': readiness['images_pending'], 'active_imports': readiness['active_imports'],
        'clinical': {**(workflow.get('clinical') or {}), 'age': patient.age}, 'archived': archived,
        'report_reset_revision': workflow.get('report_reset', {}).get('revision', 0),
        'model_stages': [], 'stages': {k: job_view(v, refresh_mri_position=k == 'segmentation') for k,v in chain.items()},
        'jobs': history, 'stage_states': stages_info,
        'one_click': visible_flow(exam, chain, report),
        'one_click_blocker': centroid_pet_reference_problem(rows, selected, chain.get('alignment')),
        'report': {'id': report.id, 'status': report.status, 'summary': report.summary, 'risk_level': report.risk_level,
                   'revision': report.revision, 'evidence_stale': not evidence_current} if report else None,
        'cards': [{'key':'images','title':'影像导入与核查','status':'已核查' if not problems else label if label in ['待导入','待核查'] else '待核查','enabled':True},
            {'key':'analysis','title':'影像分析','status':'已完成' if prediction_complete else label if chain else '待分析','enabled':not problems},
            {'key':'report','title':'诊断报告','status':{'confirmed':'已完成','pending_review':'草稿','returned':'草稿','draft':'草稿'}.get(report.status,'草稿') if report else '待编写','enabled':True},
            {'key':'archive','title':'归档','status':'已归档' if archived else '待归档','enabled':bool(report and report.status=='confirmed' and report_ready)}]}


@router.get('/examinations/{eid}/workflow')
def get_workflow(eid:int, request:Request, user=Depends(clinical), db:Session=Depends(db_session)):
    return workflow_with_models(db, examination(db, eid), request.app.state.settings)


def workflow_with_models(db, exam, settings):
    result = state(db, exam)
    result['model_stages'] = [s for s in providers.catalog(settings) if s['id'] in PHASES]
    # 模型限制按 provider 隔离，后续替换对齐模型无需修改导入流程。
    for stage in result['model_stages']:
        for option in stage['options']:
            problem = provider_input_problem(db, result['selected_series'], stage['id'], option['id'])
            if not problem and option['id'] == providers.CENTROID_ALIGNMENT_PROVIDER:
                segmentation = result['stages'].get('segmentation') or {}
                if segmentation.get('status') == 'succeeded':
                    problem = centroid_input_problem(segmentation['result'])
            if problem:
                option['ready'] = False
                option['problems'].append(problem)
    return result


def centroid_input_problem(result):
    if not result.get('ct_segmentation'):
        return '这是旧版分割结果，请重新执行前列腺分割以生成 CT 分割参考掩膜'
    if not (result.get('mri_localization') and result.get('ct_localization')):
        return '请在前列腺分割中核对 MRI 全腺掩膜和 CT 分割参考掩膜，以确定两边的质心'
    return ''


def provider_input_problem(db, selected: dict, phase: str, provider_id: str) -> str:
    from app.modules.imaging.storage import model_input_metadata
    spec = providers.REGISTRY[phase][provider_id]
    intensity_requirements = {kind: allowed for item in providers.step_specs(phase, spec)
                              for kind, allowed in item.nifti_intensities.items()}
    for kind, allowed in intensity_requirements.items():
        row = db.get(ImagingSeries, selected.get(kind)) if selected.get(kind) else None
        if not row or row.file_format != 'nifti':
            continue
        space = model_input_metadata(row).get('intensity', {}).get('space')
        if space not in allowed:
            if kind == 'pet' and space in {'pet_bqml', 'pet_suvbw'} and 'pet_raw' in allowed:
                return '当前风险模型需要 PET 原始存储像素，请选择原始 DICOM 或保存了原始像素的 NIfTI'
            return f'请在序列核查中设置 {kind.upper()} NIfTI 的强度单位及换算参数'
    return ''


def _clinical_value_changed(name, previous, value):
    if name == 'ft_psa' and previous is not None and value is not None:
        # A formatting-only edit also persists, without invalidating the risk assessment.
        return Decimal(str(previous)) != Decimal(str(value))
    return previous != value


def update_clinical(exam, payload: ClinicalInput):
    workflow = exam.workflow or {}
    previous = workflow.get('clinical') or {}
    values = {**previous, **payload.model_dump(exclude={'age'}, exclude_unset=True)}
    age_changed = 'age' in payload.model_fields_set and exam.patient.age != payload.age
    if age_changed:
        exam.patient.age = payload.age
        exam.patient.updated_at = now()
    changed = age_changed or any(_clinical_value_changed(name, previous.get(name), value) for name, value in values.items())
    exam.workflow = {**workflow, 'clinical': values,
                     'clinical_revision': workflow.get('clinical_revision', 0) + int(changed)}


@router.put('/examinations/{eid}/workflow/clinical')
def save_clinical(eid: int, payload: ClinicalInput, request: Request, user=Depends(clinical), db: Session=Depends(db_session)):
    exam = examination(db, eid, True)
    if (exam.workflow or {}).get('archived_report_id'):
        raise HTTPException(409, '检查已归档')
    service.ensure_analysis_idle(db, eid)
    update_clinical(exam, payload)
    audit(db, request, user, '保存分析资料', exam.exam_number, '、'.join(sorted(payload.model_fields_set)))
    db.commit()
    return workflow_with_models(db, exam, request.app.state.settings)


@router.post('/examinations/{eid}/workflow/confirm-series')
def confirm_series(
    eid: int,
    request: Request,
    modality: Literal['MRI', 'CT', 'PET'] | None = None,
    series_type: Literal['T2WI', 'DWI', 'ADC', 'CT', 'PET', 'other'] | None = None,
    user=Depends(clinical),
    db: Session = Depends(db_session),
):
    exam = examination(db, eid, True)
    service.ensure_analysis_idle(db, eid)
    if (exam.workflow or {}).get('archived_report_id'):
        raise HTTPException(409, '检查已归档')
    active_import = db.scalar(select(ImportJob.id).where(
        ImportJob.examination_id == eid, ImportJob.status.in_(service.ACTIVE_IMPORTS)).limit(1))
    if active_import:
        raise HTTPException(409, '影像正在导入，请等待导入结束后再核查')
    query = select(ImagingSeries).join(ImagingStudy).where(ImagingStudy.examination_id == eid)
    if modality is not None:
        query = query.where(ImagingSeries.modality == modality)
    if series_type is not None:
        query = query.where(ImagingSeries.series_type == series_type)
    scope = ' / '.join(dict.fromkeys(value for value in (modality, series_type) if value))
    rows = db.scalars(query).all()
    if not rows:
        if scope:
            raise HTTPException(409, f'{scope} 暂无可核查序列')
        raise HTTPException(409, '暂无可核查序列，请先完成影像导入')
    count = 0
    items = []
    for row in rows:
        issue = review_issue(row)
        status = 'blocked' if issue else 'already_confirmed' if row.review_status == 'confirmed' else 'confirmed'
        if status == 'confirmed':
            row.review_status = 'confirmed'
            count += 1
            clear_classification_notice(row)
        items.append({'series_id': row.id, 'status': status, 'reason': issue})
    if count:
        workflow = exam.workflow or {}
        exam.workflow = {**workflow, 'revision': workflow.get('revision', 0) + 1}
    audit(db, request, user, f'核查 {scope}' if scope else '一键核查', exam.exam_number, f'确认 {count} 个序列')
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


@router.post('/examinations/{eid}/analysis/one-click', status_code=202)
def one_click(eid:int, payload:FlowModels, request:Request, user=Depends(clinical), db:Session=Depends(db_session)):
    return start_flow(db, eid, payload.model_dump(), user, request)


@router.post('/examinations/{eid}/analysis/stages',status_code=201)
def start_stage(eid:int,payload:StageInput,request:Request,user=Depends(clinical),db:Session=Depends(db_session)):
    return submit_stage(eid, payload, request.app.state.settings, user, db, request=request)


def submit_stage(eid, payload, settings, user, db, *, request=None, flow_id=None):
    exam=examination(db,eid,True)
    service.ensure_analysis_idle(db,eid,flow_id=flow_id)
    if (exam.workflow or {}).get('archived_report_id'):
        raise HTTPException(409,'检查已归档')
    _,selected,problems=choices(db,exam)
    if problems:
        raise HTTPException(409,'；'.join(problems))
    spec=providers.REGISTRY[payload.phase].get(payload.provider_id)
    if spec is None:
        raise HTTPException(422,'未登记的模型')
    input_problem = provider_input_problem(db, selected, payload.phase, payload.provider_id)
    if input_problem:
        raise HTTPException(422, input_problem)
    problems = [problem for item in providers.step_specs(payload.phase, spec)
                for problem in providers.availability(settings, item)]
    if problems:
        raise HTTPException(503,'；'.join(problems))
    chain,_=current_jobs(db,exam)
    parent=None
    if payload.phase=='segmentation':
        if payload.clinical is not None:
            update_clinical(exam, payload.clinical)
        inputs=AnalysisInput(patient_id=exam.patient_id,examination_id=eid,
            **{f'{k}_series_id':v for k,v in selected.items()})
        snapshot=service.snapshot_inputs(db,exam,inputs)
    else:
        parent=chain.get(PHASES[PHASES.index(payload.phase)-1])
        if parent is None or parent.status != 'succeeded':
            raise HTTPException(409, '请先完成上一步分析')
        from app.modules.imaging.spatial import CONTRACT_VERSION, validate_range
        snapshot=deepcopy(parent.input_snapshot)
        if payload.phase == 'alignment':
            automatic = spec.id == providers.CENTROID_ALIGNMENT_PROVIDER
            if automatic:
                problem = centroid_input_problem(parent.result)
                if problem:
                    raise HTTPException(409, problem)
            elif payload.mri_range is None or payload.ct_range is None:
                raise HTTPException(422, '请在影像中选择 MRI 和 CT 的对齐范围')
            from app.modules.imaging.storage import model_input_metadata
            from .artifacts import cached_sha256
            from app.core import storage
            # Older full-volume segmentations remain usable after their exact
            # original input and geometry have been revalidated.
            for kind, old in snapshot.get('series', {}).items():
                row = db.get(ImagingSeries, old['series_id'])
                if row is None or row.id != selected.get(kind) or cached_sha256(storage.absolute_path(row.volume_id, row.nifti_path)) != old['sha256']:
                    raise HTTPException(409, '分割对应的原始影像已变化，请重新分割')
                old['model_input_metadata'] = model_input_metadata(row)
            snapshot['spatial_contract'] = CONTRACT_VERSION
            snapshot['alignment_provider_id'] = spec.id
            if automatic:
                for key in ('mri_range', 'ct_range', 'range_geometry'):
                    snapshot.pop(key, None)
            else:
                for kind, key, chosen in [('t2w', 'mri_range', payload.mri_range), ('ct', 'ct_range', payload.ct_range)]:
                    try:
                        geometry = snapshot['series'][kind]['model_input_metadata']['geometry']
                        snapshot.setdefault('range_geometry', {})[key] = validate_range(chosen.model_dump(), geometry)
                    except (ValueError, KeyError) as error:
                        raise HTTPException(422, f'{kind.upper()} 对齐范围无效，请重新看图选择：{error}') from error
                    snapshot[key] = chosen.model_dump()
    if payload.phase == 'prediction':
        if parent.input_snapshot.get('spatial_contract') != CONTRACT_VERSION:
            raise HTTPException(409, '该对齐结果使用旧空间规则，请重新对齐后再进行风险预测')
        if parent.result.get('pet_alignment_status', 'aligned') != 'aligned':
            raise HTTPException(409, parent.result.get('pet_alignment_reason') or '当前对齐结果缺少 PET 掩膜，无法开始风险评估')
        if payload.clinical is not None:
            update_clinical(exam, payload.clinical)
        workflow = exam.workflow or {}
        values = ClinicalInput.model_validate({**(workflow.get('clinical') or {}), 'age': exam.patient.age}).model_dump()
        snapshot['clinical'] = {name: 0 if value is None else value for name, value in values.items()}
        snapshot['clinical_defaulted'] = [name for name, value in values.items() if value is None]
        snapshot['clinical_revision'] = workflow.get('clinical_revision', 0)
    snapshot.update(phase=payload.phase, parent_job_id=parent.id if parent else None,
                    parent_mask_revision=((parent.result.get('revision') or {}).get('id', '') if parent else ''),
                    workflow_revision=(exam.workflow or {}).get('revision', 0))
    stages = ['localization', payload.phase]
    if payload.phase == 'segmentation':
        stages.append(providers.CT_SEGMENTATION)
    identity = providers.snapshot(settings, {payload.phase: payload.provider_id}, stages=stages)
    if parent:
        for phase in PHASES[:PHASES.index(payload.phase)]:
            identity[phase]=parent.provider_snapshot[phase]
        if providers.CT_SEGMENTATION in parent.provider_snapshot:
            identity[providers.CT_SEGMENTATION] = parent.provider_snapshot[providers.CT_SEGMENTATION]
        if payload.phase != 'alignment':
            identity['localization']=parent.provider_snapshot['localization']
    # 一次流程 = 磁盘上一个共享目录（run_dir）。DB 中每个阶段仍是独立任务行，
    # job_no 必须唯一，后续阶段从父任务继承 run_dir，保证产物落在同一 JOB 目录。
    head = chain.get('segmentation')
    run_dir = ((parent.input_snapshot or {}).get('run_dir') or parent.job_no) if parent else None
    if not run_dir and head is not None and (head.input_snapshot or {}).get('workflow_revision') == snapshot['workflow_revision']:
        run_dir = (head.input_snapshot or {}).get('run_dir') or head.job_no
    job_no = f'JOB-{now():%Y%m%d}-{secrets.token_hex(6).upper()}'
    snapshot['run_dir'] = run_dir or job_no
    job=AnalysisJob(job_no=job_no,patient_id=exam.patient_id,
        examination_id=eid,modality='MRI + CT + PET',created_by=user.id,input_snapshot=snapshot,provider_snapshot=identity,result={},volume_id='v01')
    db.add(job)
    if flow_id:
        db.flush()
        flow = exam.workflow['one_click']
        exam.workflow = {**exam.workflow, 'one_click': {**flow, 'phase': payload.phase, 'job_id': job.id}}
    if request:
        audit(db,request,user,'启动分步分析',exam.exam_number,payload.phase)
    db.commit()
    try:
        sent=tasks.dispatch(job.id);db.refresh(job);job.celery_task_id=sent.id or '';db.commit()
    except Exception:
        db.rollback();db.refresh(job)
        if job.status=='queued':
            job.status='failed';job.error='任务队列不可用';db.commit()
        raise HTTPException(503,'任务未能入队') from None
    return job_view(job)


class StageConfirmation(BaseModel):
    mask_revision: str = Field(max_length=64)


@router.post('/analysis-jobs/{job_id}/confirm')
def confirm_stage(job_id:int,request:Request,user=Depends(clinical),db:Session=Depends(db_session),
                  payload: StageConfirmation | None = None):
    job=db.get(AnalysisJob,job_id)
    if job is None: raise HTTPException(404,'任务不存在')
    if job.status != 'succeeded': raise HTTPException(409, '任务尚未完成')
    # Expensive legacy checks run before acquiring the examination write lock.
    # Re-read and compare the exact version after locking before committing.
    baseline = deepcopy(job.result)
    if payload is not None and payload.mask_revision != (baseline.get('revision') or {}).get('id', ''):
        raise HTTPException(409, '标注版本已更新，请重新打开结果核对后确认')
    if baseline.get('review_status') != 'confirmed':
        from .confirmation import validate_for_confirmation
        validate_for_confirmation(job)
    exam=examination(db,job.examination_id,True)
    job = db.scalar(select(AnalysisJob).where(AnalysisJob.id == job_id).with_for_update().execution_options(populate_existing=True))
    if job is None or job.result != baseline:
        raise HTTPException(409, '结果版本已变化，请重新打开结果确认')
    service.ensure_analysis_idle(db,exam.id)
    chain,_=current_jobs(db,exam)
    if job not in chain.values() or job.status!='succeeded' or choices(db,exam)[2]:
        raise HTTPException(409,'该结果已过期或未完成，请使用当前流程结果')
    # Older clients may still call this endpoint for a completed prediction.
    if job == chain.get('prediction') or baseline.get('review_status') == 'confirmed':
        return job_view(job)
    job.result={**job.result,'review_status':'confirmed','confirmed_by':user.id,'confirmed_at':now().isoformat()}
    audit(db,request,user,'确认分析结果',job.job_no)
    db.commit();return job_view(job)


class ReportInput(BaseModel):
    summary: str=Field(min_length=1,max_length=20000)
    risk_level: Literal['low','medium','high','unknown']='unknown'


@router.post('/examinations/{eid}/workflow/report')
def confirm_report(eid:int,payload:ReportInput,request:Request,user=Depends(clinical),db:Session=Depends(db_session)):
    raise HTTPException(409, '请通过报告编辑页面保存或完成报告')


@router.post('/examinations/{eid}/workflow/archive')
def archive(eid:int,request:Request,user=Depends(clinical),db:Session=Depends(db_session)):
    exam=examination(db,eid,True);service.ensure_analysis_idle(db,eid);info=state(db,exam)
    if not info['cards'][3]['enabled']: raise HTTPException(409,'请先确认诊断报告')
    exam.workflow={**(exam.workflow or {}),'archived_report_id':info['report']['id'],'archived_at':now().isoformat(),'archived_by':user.id}
    audit(db,request,user,'归档检查',exam.exam_number);db.commit();return state(db,exam)


class UnarchiveInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    report_id: int = Field(gt=0)
    revision: int = Field(ge=0)


@router.post('/examinations/{eid}/workflow/unarchive')
def unarchive(eid: int, payload: UnarchiveInput, request: Request, user=Depends(clinical), db: Session=Depends(db_session)):
    from app.modules.reports.editor import Edit, change_report, current_report
    exam = examination(db, eid, True)
    service.ensure_analysis_idle(db, eid)
    report = current_report(db, exam)
    workflow = dict(exam.workflow or {})
    if not workflow.get('archived_report_id'):
        raise HTTPException(409, '检查已取消归档，请重新加载')
    if (not report or report.id != payload.report_id or report.revision != payload.revision
            or workflow['archived_report_id'] != report.id or report.status != 'confirmed'):
        raise HTTPException(409, '归档报告已变化，请重新加载后操作')
    archived = {key: workflow.pop(key, None) for key in ('archived_report_id', 'archived_at', 'archived_by')}
    exam.workflow = workflow
    change_report(db, exam, report, Edit(action='amend', revision=payload.revision, reason='取消归档后重新编辑'), user)
    report.history = [*report.history[:-1], {**report.history[-1], 'previous_archive': archived}]
    audit(db, request, user, '取消归档检查', exam.exam_number, f'报告 {report.id} 恢复草稿，版本 {report.revision}')
    db.commit()
    return state(db, exam)
