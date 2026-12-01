"""Current examination statistics and physician-entered detection conclusions."""
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload

from app.core.security import audit, db_session, require_roles
from app.models import AnalysisJob, Examination, ImportJob, Patient, Report, now

router = APIRouter(tags=['统计首页'])
clinical = require_roles('doctor', 'admin')
PHASES = ('segmentation', 'alignment', 'prediction')


def prediction_age_current(exam, snapshot):
    clinical = snapshot.get('clinical') or {}
    if 'age' not in clinical or (exam.workflow or {}).get('archived_report_id'):
        return True
    age = None if 'age' in (snapshot.get('clinical_defaulted') or []) else clinical['age']
    return age == exam.patient.age


def current_chain(exam, jobs):
    """Match workflow lineage, including deletion tombstones; never count revisions twice."""
    workflow = exam.workflow or {}
    revision = workflow.get('revision', 0)
    clinical_revision = workflow.get('clinical_revision', 0)
    parent, parent_mask_revision, chain = None, '', {}
    for phase in PHASES:
        candidates = (item for item in jobs
            if (item.input_snapshot or {}).get('phase') == phase
            and item.input_snapshot.get('workflow_revision') == revision
            and (phase != 'prediction' or (item.input_snapshot.get('clinical_revision', 0) == clinical_revision
                                          and prediction_age_current(exam, item.input_snapshot)))
            and item.input_snapshot.get('parent_job_id') == parent
            and (item.input_snapshot.get('parent_mask_revision') or '') == parent_mask_revision
            and not item.input_snapshot.get('historical_import')
            and not (item.result or {}).get('imported_history'))
        job = next(candidates, None)
        if job is not None and job.status in {'failed', 'canceled'}:
            # A failed rerun can fall back to a successful version with the
            # same inputs and parent, up to the most recent deletion.
            for previous in candidates:
                if previous.status == 'deleted':
                    break
                if previous.status == 'succeeded':
                    job = previous
                    break
        if job is None or job.status == 'deleted':
            break
        chain[phase], parent = job, job.id
        parent_mask_revision = ((job.result or {}).get('revision') or {}).get('id', '')
    return chain


def report_sources_current(report, chain, workflow):
    """Check the same source versions as the report editor without per-row SQL."""
    from app.modules.analysis.hotspots import matches_alignment
    from app.modules.reports.ai_draft import report_hotspot_revision
    recorded = (report.document or {}).get('analysis_evidence') if report else None
    if not recorded:
        return True
    prediction = chain.get('prediction')
    if prediction and prediction.status != 'succeeded':
        prediction = None
    alignment = chain.get('alignment')
    hotspots = (workflow or {}).get('hotspots') or {}
    if (not alignment or alignment.status != 'succeeded'
            or not matches_alignment(hotspots, alignment)
            or hotspots.get('status') != 'succeeded' or not report_hotspot_revision(hotspots)):
        hotspots = {}
    return (recorded.get('alignment_job_id') == hotspots.get('source_job_id')
            and recorded.get('hotspot_revision') == report_hotspot_revision(hotspots)
            and recorded.get('prediction_job_id') == (prediction.id if prediction else None))


def analysis_complete(chain):
    return len(chain) == len(PHASES) and all(job.status == 'succeeded' for job in chain.values())


def report_ready(report, chain, busy=False, workflow=None):
    return bool(not busy and report and report.status == 'confirmed' and (report.job_id is None or analysis_complete(chain))
                and report_sources_current(report, chain, workflow))


def detection_current(exam, prediction, report):
    recorded = (exam.workflow or {}).get('detection', {})
    return bool(recorded and report and report.status == 'confirmed'
        and recorded.get('prediction_job_id') == (prediction.id if prediction else None)
        and recorded.get('report_id') == report.id
        and recorded.get('report_revision', 0) == report.revision
        and recorded.get('workflow_revision', 0) == (exam.workflow or {}).get('revision', 0))


def summarize(exams, jobs, reports, patient_count, active_imports=()):
    grouped = defaultdict(list)
    for job in sorted(jobs, key=lambda item: item.id, reverse=True):
        grouped[job.examination_id].append(job)
    reports_by_job = {report.job_id: report for report in reports if report.job_id is not None}
    manual_reports = {report.examination_id: report for report in sorted(reports, key=lambda item: item.id)
        if report.job_id is None}
    importing = set(active_imports)
    counts = Counter(total_patients=patient_count, total_examinations=len(exams),
        completed=0, pending=0, running=0, failed=0, confirmed_reports=0, sample_reports=0,
        detection_positive=0, detection_negative=0, detection_unknown=0, detection_sample=0)
    risks = Counter(low=0, medium=0, high=0, unknown=0)
    trend = defaultdict(lambda: {'examinations': 0, 'completed': 0})
    for exam in exams:
        day = exam.exam_date.isoformat()
        trend[day]['examinations'] += 1
        chain = current_chain(exam, grouped[exam.id])
        complete = exam.id not in importing and analysis_complete(chain)
        prediction = chain.get('prediction')
        # Use the report shown by the editor: latest manual report first, otherwise
        # the current prediction's report. Sample prose does not invalidate the
        # risk level explicitly entered by the physician when completing it.
        report = manual_reports.get(exam.id) or (reports_by_job.get(prediction.id) if prediction else None)
        ready = report_ready(report, chain, exam.id in importing or any(
            job.status in {'queued', 'running', 'retrying'} for job in grouped[exam.id]), exam.workflow)
        if ready:
            counts['confirmed_reports'] += 1
            counts['sample_reports'] += int(bool((report.document or {}).get('ai_demo')))
            risks[report.risk_level if report.risk_level in risks else 'unknown'] += 1
        if ready or complete:
            detection = (exam.workflow or {}).get('detection', {})
            if ready and detection_current(exam, prediction, report) and detection.get('outcome') in {'positive', 'negative'}:
                counts['detection_' + detection['outcome']] += 1
                counts['detection_sample'] += int(bool((report.document or {}).get('ai_demo')))
            else:
                counts['detection_unknown'] += 1
        if not complete:
            status = 'running' if exam.id in importing or any(job.status in {'queued', 'running', 'retrying'} for job in chain.values()) else (
                'failed' if any(job.status == 'failed' for job in chain.values()) else 'pending')
            counts[status] += 1
            continue
        counts['completed'] += 1
        trend[day]['completed'] += 1
    known_risks = risks['low'] + risks['medium'] + risks['high']
    known_detection = counts['detection_positive'] + counts['detection_negative']
    return {'counts': dict(counts), 'risk_distribution': dict(risks),
        'high_risk_percent': round(risks['high'] / known_risks * 100, 1) if known_risks else None,
        'detection_percent': round(counts['detection_positive'] / known_detection * 100, 1) if known_detection else None,
        'risk_denominator': known_risks, 'detection_denominator': known_detection,
        'trend': [{'date': day, **value} for day, value in sorted(trend.items())],
        'generated_at': datetime.now(timezone.utc).isoformat()}


@router.get('/statistics', dependencies=[Depends(clinical)])
def statistics(start: date | None = Query(None), end: date | None = Query(None), db: Session = Depends(db_session)):
    if start and end and start > end:
        raise HTTPException(422, '开始日期不能晚于结束日期')
    statement = select(Examination).options(joinedload(Examination.patient).load_only(Patient.age))
    if start:
        statement = statement.where(Examination.exam_date >= start)
    if end:
        statement = statement.where(Examination.exam_date <= end)
    exams = list(db.scalars(statement.order_by(Examination.exam_date, Examination.id)))
    ids = [exam.id for exam in exams]
    jobs = list(db.scalars(select(AnalysisJob).where(AnalysisJob.examination_id.in_(ids)))) if ids else []
    reports = list(db.scalars(select(Report).where(Report.examination_id.in_(ids)))) if ids else []
    active = list(db.scalars(select(ImportJob.examination_id).where(ImportJob.examination_id.in_(ids),
        ImportJob.status.in_(['uploading', 'queued', 'parsing', 'converting'])))) if ids else []
    patients = len({exam.patient_id for exam in exams}) if start or end else db.scalar(select(func.count()).select_from(Patient))
    return {**summarize(exams, jobs, reports, patients, active),
        'filters': {'start': start, 'end': end, 'date_basis': 'examination_date'}}


def detection_context(db, eid, *, lock=False):
    statement = select(Examination).where(Examination.id == eid)
    exam = db.scalar(statement.with_for_update().execution_options(populate_existing=True) if lock else statement)
    if exam is None:
        raise HTTPException(404, '检查不存在')
    jobs = list(db.scalars(select(AnalysisJob).where(AnalysisJob.examination_id == eid).order_by(AnalysisJob.id.desc())))
    chain = current_chain(exam, jobs)
    prediction = chain.get('prediction')
    from app.modules.reports.editor import current_report
    report = current_report(db, exam, prediction)
    active_imports = db.scalar(select(func.count()).select_from(ImportJob).where(ImportJob.examination_id == eid,
        ImportJob.status.in_(['uploading', 'queued', 'parsing', 'converting'])))
    busy = bool(active_imports or any(job.status in {'queued', 'running', 'retrying'} for job in jobs))
    sources_current = report_sources_current(report, chain, exam.workflow)
    editable = report_ready(report, chain, busy, exam.workflow) and not (exam.workflow or {}).get('archived_report_id')
    return exam, prediction, report, editable, sources_current


def detection_view(exam, prediction, report, editable, sources_current=True):
    recorded = (exam.workflow or {}).get('detection', {})
    current = sources_current and detection_current(exam, prediction, report)
    blocked_reason = '' if editable else ('已归档，取消归档并重新完成报告后可登记结论。' if (exam.workflow or {}).get('archived_report_id')
        else '报告引用的分析结果已更新，请重新引用并确认报告后登记结论。' if not sources_current
        else '请先完成当前报告，并等待影像导入或分析结束后登记结论。')
    return {'outcome': recorded.get('outcome', 'unknown') if current else 'unknown',
        'note': recorded.get('note', '') if current else '', 'updated_at': recorded.get('updated_at') if current else None,
        'version': recorded.get('updated_at', ''), 'prediction_job_id': prediction.id if prediction else None,
        'report_id': report.id if report else None, 'report_revision': report.revision if report else 0,
        'workflow_revision': (exam.workflow or {}).get('revision', 0),
        'editable': bool(editable), 'stale': bool(recorded and not current), 'blocked_reason': blocked_reason}


class DetectionInput(BaseModel):
    outcome: Literal['positive', 'negative', 'unknown']
    note: str = Field(default='', max_length=500)
    expected_version: str = Field(default='', max_length=80)
    prediction_job_id: int | None
    report_id: int = Field(gt=0)
    report_revision: int = Field(ge=0)
    workflow_revision: int = Field(ge=0)


@router.get('/examinations/{eid}/detection', dependencies=[Depends(clinical)])
def get_detection(eid: int, db: Session = Depends(db_session)):
    return detection_view(*detection_context(db, eid))


@router.post('/examinations/{eid}/detection')
def save_detection(eid: int, payload: DetectionInput, request: Request, user=Depends(clinical), db: Session = Depends(db_session)):
    exam, prediction, report, editable, sources_current = detection_context(db, eid, lock=True)
    if not editable:
        raise HTTPException(409, '请先完成当前报告并等待影像任务结束；已归档检查请先取消归档')
    current = (exam.workflow or {}).get('detection', {})
    if (current.get('updated_at', '') != payload.expected_version
            or (prediction.id if prediction else None) != payload.prediction_job_id
            or report.id != payload.report_id or report.revision != payload.report_revision
            or (exam.workflow or {}).get('revision', 0) != payload.workflow_revision):
        raise HTTPException(409, '结论或分析版本已变化，请重新加载后填写')
    recorded = {'outcome': payload.outcome, 'note': payload.note.strip(),
        'prediction_job_id': payload.prediction_job_id, 'report_id': report.id, 'report_revision': report.revision,
        'workflow_revision': payload.workflow_revision, 'updated_at': now().isoformat() + 'Z', 'updated_by': user.id}
    exam.workflow = {**(exam.workflow or {}), 'detection': recorded,
        'detection_history': [*((exam.workflow or {}).get('detection_history') or []), {'before': current, 'after': recorded}]}
    audit(db, request, user, '登记检出结论', exam.exam_number, payload.outcome)
    db.commit()
    return detection_view(exam, prediction, report, editable, sources_current)
