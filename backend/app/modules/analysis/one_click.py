"""Resume a full analysis from its durable examination state, one queue item at a time."""
import logging
from datetime import timedelta
from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import OperationalError

from app.celery_app import celery
from app.core import task_runtime
from app.core.security import audit
from app.models import AnalysisJob, User, now
from app.modules.imaging.spatial import CONTRACT_VERSION
from . import providers, service
from .contracts import ZONES

logger = logging.getLogger(__name__)


class FlowModels(BaseModel):
    model_config = ConfigDict(extra='forbid')
    segmentation: str = Field(min_length=1, max_length=100)
    alignment: str = Field(min_length=1, max_length=100)
    prediction: str = Field(min_length=1, max_length=100)


def public_flow(flow):
    if flow:
        return {key: flow[key] for key in ('id', 'status', 'phase', 'error', 'report_id') if key in flow}
    return None


def _save(exam, flow, **changes):
    flow = {**flow, **changes}
    exam.workflow = {**(exam.workflow or {}), 'one_click': flow}
    return flow


def _matches_job(phase, job, models):
    if not job or job.status != 'succeeded':
        return False
    spec = providers.REGISTRY[phase][models[phase]]
    identity = (job.provider_snapshot or {}).get(phase) or {}
    if identity.get('id') != spec.id:
        return False
    if identity.get('version') != spec.version:
        stages = ('segmentation', providers.CT_SEGMENTATION, 'localization') if phase == 'segmentation' else (phase,)
        if (job.input_snapshot.get('spatial_contract') != CONTRACT_VERSION
                or not providers.equivalent_renamed_snapshot(task_runtime.settings(), models, job.provider_snapshot, stages)):
            return False
    if phase == 'segmentation':
        from .workflow import centroid_input_problem
        return not centroid_input_problem(job.result)
    if phase == 'alignment':
        from .prostate_location import uses_legacy_mri_location
        if (job.input_snapshot.get('spatial_contract') != CONTRACT_VERSION
                or job.result.get('alignment_method') != 'centroid_translation'
                or uses_legacy_mri_location(job.result.get('mri_localization'))):
            return False
        required = {'t2w', 'ct'}
        if job.result.get('pet_alignment_status', 'aligned') == 'aligned':
            required.add('pet')
        for kind in ('dwi', 'adc'):
            if job.input_snapshot.get(kind + '_series_id'):
                required.add(kind)
        sources = {item['kind']: item for item in (job.result.get('alignment') or [])}
        ranges = job.result.get('mapped_mask_ranges') or {}
        if any(set(sources.get(kind, {}).get('masks') or {}) != set(ZONES) for kind in required):
            return False
        for kind in (set(sources) | required) - {'t2w'}:
            coverage = ranges.get(kind) or {}
            if not (coverage.get('order') == 'head_to_foot' and coverage.get('index_base') == 1
                    and 1 <= coverage.get('start', 0) <= coverage.get('end', 0)):
                return False
    return True


def _evidence_key(exam, chain):
    heatmap = (exam.workflow or {}).get('hotspots') or {}
    return {
        'jobs': {phase: [job.id, (job.result.get('revision') or {}).get('id')]
                 for phase, job in chain.items()},
        'heatmap': heatmap.get('revision'), 'review': heatmap.get('review_revision'),
        'targets': heatmap.get('targets_revision'), 'targets_status': heatmap.get('targets_status'),
    }


def visible_flow(exam, chain, report):
    flow = (exam.workflow or {}).get('one_click') or {}
    if flow.get('status') == 'succeeded' and (
        not report or report.id != flow.get('report_id') or flow.get('evidence') != _evidence_key(exam, chain)
    ):
        return None
    return public_flow(flow)


def start(db, eid, models, user, request):
    from app.modules.reports.editor import current_report
    from .workflow import centroid_pet_reference_problem, choices, current_jobs, examination, provider_input_problem

    exam = examination(db, eid, True)
    workflow = exam.workflow or {}
    flow = workflow.get('one_click') or {}
    if flow.get('status') in service.ACTIVE:
        if flow.get('models') != models:
            raise HTTPException(409, '已有一键分析正在使用另一组模型，请等待当前流程结束')
        return public_flow(flow)
    if workflow.get('archived_report_id'):
        raise HTTPException(409, '检查已归档')
    service.ensure_analysis_idle(db, eid)
    rows, selected, problems = choices(db, exam)
    if problems:
        raise HTTPException(409, '；'.join(problems))
    for phase, name in models.items():
        if name not in providers.REGISTRY[phase]:
            raise HTTPException(422, '未登记的模型')
    chain, _ = current_jobs(db, exam, summaries=True)
    if flow.get('status') == 'succeeded' and models == flow.get('models'):
        current = visible_flow(exam, chain, current_report(db, exam, chain.get('prediction')))
        if current and all(_matches_job(phase, chain.get(phase), models) for phase in models):
            return current
    if models['alignment'] == providers.CENTROID_ALIGNMENT_PROVIDER:
        alignment = chain.get('alignment')
        reusable = alignment if _matches_job('alignment', alignment, models) else None
        problem = centroid_pet_reference_problem(rows, selected, reusable)
        if problem:
            raise HTTPException(409, problem)
    for phase, name in models.items():
        problem = provider_input_problem(db, selected, phase, name)
        if problem:
            raise HTTPException(422, problem)

    flow = _save(exam, {}, id=uuid4().hex, models=models, actor_id=user.id,
                 status='queued', phase='segmentation', workflow_revision=workflow.get('revision', 0))
    audit(db, request, user, '一键分析并生成报告', exam.exam_number)
    db.commit()
    try:
        advance.apply_async(args=[eid, flow['id']], queue='analysis')
    except Exception:
        _fail(eid, flow['id'], '任务队列不可用，请稍后重试')
        raise HTTPException(503, '一键分析未能入队') from None
    return public_flow(flow)


def _advance_once(db, eid, token):
    from app.modules.reports.editor import sync_analysis_draft
    from . import hotspots
    from .workflow import PHASES, StageInput, current_jobs, examination, submit_stage

    exam = examination(db, eid, True)
    workflow = exam.workflow or {}
    flow = workflow.get('one_click') or {}
    if flow.get('id') != token or flow.get('status') not in service.ACTIVE:
        return False
    if workflow.get('archived_report_id') or flow['workflow_revision'] != workflow.get('revision', 0):
        raise ValueError('影像核查或归档状态已变化，请重新核对')
    actor = db.get(User, flow['actor_id'])
    if not actor or not actor.active or not {'admin', 'doctor'}.intersection(actor.roles or []):
        raise ValueError('提交人的诊疗权限已变更')

    if flow.get('job_id'):
        # A failed rerun can be hidden behind an earlier successful result in the
        # manual workflow. Observe the actual submitted task before reusing it.
        job = db.get(AnalysisJob, flow['job_id'])
        if job and job.status in service.ACTIVE:
            if (job.status == 'queued' and not job.celery_task_id
                    and job.created_at < now() - timedelta(seconds=30)):
                # The worker may have stopped after creating the row and before
                # publishing it. The existing job's execution lease deduplicates delivery.
                from .tasks import dispatch
                job.celery_task_id = dispatch(job.id).id
                db.commit()
            return True
        if not job or job.status != 'succeeded':
            raise ValueError((job.error or job.stage) if job else '分析任务已删除')
    chain, _ = current_jobs(db, exam, summaries=True)
    for phase in PHASES:
        if _matches_job(phase, chain.get(phase), flow['models']):
            continue
        db.info['flow_phase'] = phase
        if flow.get('job_id') and phase == flow['phase']:
            raise ValueError('分割结果缺少可用于质心对齐的定位参考，请核对分割结果'
                             if phase == 'segmentation' else '本次任务未生成可复用的当前结果，请核对影像与模型')
        flow = _save(exam, flow, phase=phase, status='running')
        payload = StageInput(phase=phase, provider_id=flow['models'][phase])
        submit_stage(eid, payload, task_runtime.settings(), actor, db, flow_id=token)
        return True

    alignment = chain['alignment']
    if alignment.result.get('pet_alignment_status', 'aligned') != 'aligned':
        raise ValueError(alignment.result.get('pet_alignment_reason') or '当前对齐结果缺少 PET 掩膜')
    heatmap = workflow.get('hotspots') or {}
    if not hotspots.matches_alignment(heatmap, alignment):
        heatmap = {}
    if heatmap.get('status') != 'succeeded' or heatmap.get('display_mode') != 'heatmap':
        db.info['flow_phase'] = 'hotspots'
        flow = _save(exam, flow, phase='hotspots', status='running')
        if heatmap.get('status') in service.ACTIVE and hotspots.lease_active(heatmap):
            db.commit()
            return True
        if flow.get('heatmap_revision') and flow['heatmap_revision'] == heatmap.get('revision'):
            raise ValueError(heatmap.get('error') or '热力图任务未完成，请重试')
        hotspots.queue_heatmap(eid, hotspots.Generate(source_job_id=alignment.id), actor, db, flow_id=token)
        return True
    if heatmap.get('targets_status', 'ready' if 'targets' in heatmap else 'pending') != 'ready':
        db.info['flow_phase'] = 'targets'
        flow = _save(exam, flow, phase='targets', status='running')
        if (heatmap.get('targets_status') in {'pending', 'running'} and heatmap.get('targets_revision')
                and hotspots.targets_lease_active(heatmap)):
            db.commit()
            return True
        if flow.get('targets_revision') and flow['targets_revision'] == heatmap.get('targets_revision'):
            raise ValueError(heatmap.get('targets_error') or '靶点定位任务未完成，请重试')
        hotspots.queue_targets(eid, hotspots.LocateTargets(revision=heatmap['revision']), actor, db, flow_id=token)
        return True
    flow = _save(exam, flow, phase='report', status='running')
    db.info['flow_phase'] = 'report'
    report = sync_analysis_draft(db, exam, actor)
    _save(exam, flow, status='succeeded', report_id=report.id, evidence=_evidence_key(exam, chain))
    db.commit()
    return False


def _fail(eid, token, message, phase=None):
    from .workflow import examination
    with task_runtime.session() as db:
        exam = examination(db, eid, True)
        flow = (exam.workflow or {}).get('one_click') or {}
        if flow.get('id') == token and flow.get('status') in service.ACTIVE:
            _save(exam, flow, status='failed', phase=phase or flow['phase'], error=message[:480])
            db.commit()


@celery.task(bind=True, name='pds.advance_analysis_flow')
def advance(self, eid, token):
    db = None
    try:
        with task_runtime.session() as db:
            pending = _advance_once(db, eid, token)
        if pending:
            # Yield the single analysis worker to the actual GPU/CPU job.
            advance.apply_async(args=[eid, token], countdown=3, queue='analysis')
    except OperationalError as exc:
        if self.request.retries < 3:
            raise self.retry(exc=exc, countdown=5, max_retries=3)
        _fail(eid, token, '数据库暂不可用，请重试')
    except Exception as exc:
        logger.exception('One-click analysis failed for examination %s', eid)
        _fail(eid, token, str(exc.detail if isinstance(exc, HTTPException) else exc),
              db.info.get('flow_phase') if db is not None else None)
