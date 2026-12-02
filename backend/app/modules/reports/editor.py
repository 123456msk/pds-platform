"""Revision-controlled report editing and review, including manual reports."""
from copy import deepcopy
import os
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from app.core.security import audit, db_session, require_roles
from app.models import Examination, Patient, Report, ImportJob, now

router = APIRouter(tags=['报告编辑'])
clinical = require_roles('doctor', 'admin')
EXAMINATION_ITEM = 'AI多模态前列腺癌诊断'


class AnalysisEvidence(BaseModel):
    model_config = ConfigDict(extra='forbid')
    alignment_job_id: int | None = None
    hotspot_revision: str | None = Field(default=None, max_length=64)
    prediction_job_id: int | None = None


class Document(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    format: Literal['simple-v1', 'legacy'] = 'legacy'
    ai_demo: bool = False
    case_type: Literal['unselected', 'malignant_without_biopsy', 'benign_without_biopsy', 'biopsy_recommended'] = 'unselected'
    decision_basis: str = Field(default='', max_length=4000)
    patient_summary: str = Field(default='', max_length=4000)
    follow_up: str = Field(default='', max_length=4000)
    hotspot_revision: str = Field(default='', max_length=64)
    analysis_evidence: AnalysisEvidence | None = None
    analysis_snapshot_token: str = Field(default='', max_length=64)
    facility: str = Field(default='', max_length=150)
    department: str = Field(default='', max_length=100)
    record_number: str = Field(default='', max_length=100)
    examination_item: str = Field(default='', max_length=200)
    clinical_info: str = Field(default='', max_length=4000)
    technique: str = Field(default='', max_length=4000)
    findings: str = Field(default='', max_length=12000)
    impression: str = Field(default='', max_length=6000)
    recommendations: str = Field(default='', max_length=4000)


class Edit(BaseModel):
    model_config = ConfigDict(extra='forbid')
    revision: int = Field(ge=0)
    action: Literal['save', 'finalize', 'submit', 'approve', 'return', 'amend']
    document: Document | None = None
    risk_level: Literal['unknown', 'low', 'medium', 'high'] = 'unknown'
    reason: str = Field(default='', max_length=2000)


_UNSELECTED_PREDICTION = object()


def current_report(db, exam, prediction=_UNSELECTED_PREDICTION):
    manual = db.scalar(select(Report).where(Report.examination_id == exam.id, Report.job_id.is_(None)).order_by(Report.id.desc()))
    if manual:
        return manual
    if prediction is _UNSELECTED_PREDICTION:
        from app.modules.analysis.workflow import current_jobs
        prediction = current_jobs(db, exam)[0].get('prediction')
    return db.scalar(select(Report).where(Report.job_id == prediction.id)) if prediction else None


def context(db, exam):
    patient = db.get(Patient, exam.patient_id)
    clinical_data = (exam.workflow or {}).get('clinical') or {}
    return {'psa': clinical_data.get('psa'), 'ft_psa': clinical_data.get('ft_psa'), 'name': patient.name, 'sex': patient.sex, 'age': patient.age,
            'patient_number': patient.patient_number, 'exam_number': exam.exam_number,
            'exam_date': str(exam.exam_date), 'modalities': exam.modalities}

def sync_analysis_draft(db, exam, user):
    """Store completed analysis in the current draft, under the caller's examination lock."""
    from .ai_draft import build_draft

    report = current_report(db, exam)
    if report is None:
        raise HTTPException(409, '风险评估报告尚未生成')
    doc = deepcopy(report.document or {})
    generated = build_draft(db, exam)
    if generated.get('probability_percent') is None or generated.get('targets_status') != 'ready':
        raise HTTPException(409, '当前风险评估与靶点结果尚未就绪')
    if (doc.get('analysis_evidence') == generated['evidence'] and doc.get('ai_result') == generated
            and doc.get('analysis_snapshot_token') == generated['snapshot_token']):
        return report
    if (report.status != 'draft' or (exam.workflow or {}).get('archived_report_id')
            or (doc and doc.get('format') != 'simple-v1')):
        # Older snapshots predate the heatmap preview URL. Bind them by their
        # original evidence and contents before reusing a doctor's report.
        previous = deepcopy(doc.get('ai_result') or {})
        current = deepcopy(generated)
        previous.pop('snapshot_token', None)
        current.pop('snapshot_token', None)
        if previous.get('heatmap') and 'revision' not in previous['heatmap'] and current.get('heatmap'):
            current['heatmap'].pop('revision', None)
        if doc.get('analysis_evidence') == generated['evidence'] and previous == current:
            return report
        raise HTTPException(409, '当前报告已由医生编辑或签发，未绑定本次完整分析结果。请打开诊断报告核对后更新。')
    if not doc:
        doc = Document(format='simple-v1', record_number=exam.patient.patient_number,
                       examination_item=EXAMINATION_ITEM,
                       department=getattr(user, 'department', '') or '',
                       clinical_info=exam.notes or '').model_dump()
    before = {'document': deepcopy(report.document or {}), 'status': report.status, 'risk_level': report.risk_level}
    doc.update(ai_result=generated, analysis_evidence=generated['evidence'],
               analysis_snapshot_token=generated['snapshot_token'],
               hotspot_revision=generated['evidence']['hotspot_revision'] or '', patient=context(db, exam))
    report.document = doc
    report.updated_at = now()
    report.revision += 1
    report.history = [*(report.history or []), {
        'revision': report.revision, 'action': 'sync_analysis',
        'actor': {'id': user.id, 'name': user.display_name, 'at': report.updated_at.isoformat() + 'Z'},
        'reason': '一键分析已更新风险评估与靶点',
        'before': before, 'after': {'document': deepcopy(doc), 'status': report.status, 'risk_level': report.risk_level},
    }]
    return report


def view(db, exam, report, user=None):
    document = deepcopy((report.document or {}) if report else {})
    defaults = Document(record_number=context(db, exam)['patient_number'], examination_item=' / '.join(exam.modalities or []),
                        impression=report.summary if report else '').model_dump()
    if not report or (report.status == 'draft' and not document):
        defaults['format'] = 'simple-v1'
        defaults['impression'] = ''
        defaults['examination_item'] = EXAMINATION_ITEM
    if not report or report.status in {'draft', 'returned', 'pending_review'}:
        for key, value in {'department': getattr(user, 'department', ''), 'facility': getattr(user, 'facility', '') or os.getenv('PDS_REPORT_FACILITY', ''), 'clinical_info': exam.notes or ''}.items():
            if not document.get(key): defaults[key] = value
        document = {key: value for key, value in document.items() if value or key not in {'department', 'facility', 'clinical_info'}}
    from .ai_draft import build_draft, report_evidence_current
    generated = build_draft(db, exam)
    # Reading a report never inserts example lesions, coordinates or conclusions.
    auto_filled = False
    if document.get('ai_demo'):
        # Preserve old historical prose but remove fabricated targets from new
        # result panels, and require editing before such reports can be finalized.
        document.pop('ai_result', None)
    operator = {'id': user.id, 'name': user.display_name, 'department': getattr(user, 'department', '')} if user else None
    return {'auto_filled': auto_filled, 'evidence_stale': not report_evidence_current(db, exam, report), 'recommendation': generated, 'operator': operator, 'id': report.id if report else None, 'status': report.status if report else 'draft',
            'revision': report.revision if report else (exam.workflow or {}).get('report_reset', {}).get('revision', 0), 'risk_level': report.risk_level if report else 'unknown',
            'created_at': (report.created_at.isoformat() + 'Z') if report and report.created_at else None,
            'document': {**defaults, **document}, 'patient': (document.get('patient') if report and report.status == 'confirmed' else None) or context(db, exam),
            'history': report.history or [] if report else [], 'archived': bool((exam.workflow or {}).get('archived_report_id'))}


def examination(db, eid, lock=False):
    query = select(Examination).where(Examination.id == eid)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    exam = db.scalar(query)
    if exam is None:
        raise HTTPException(404, '检查不存在')
    return exam


@router.get('/examinations/{eid}/clinical-report')
def get_editor(eid: int, user=Depends(clinical), db=Depends(db_session)):
    exam = examination(db, eid)
    return view(db, exam, current_report(db, exam), user)


@router.get('/examinations/{eid}/clinical-report/ai-draft')
def ai_draft(eid: int, user=Depends(clinical), db=Depends(db_session)):
    from .ai_draft import build_draft
    return build_draft(db, examination(db, eid))


def validate_completion(doc):
    if doc.get('ai_demo'):
        raise HTTPException(422, '样例报告不能作为正式病例报告，请移除样例内容并重新填写')
    if doc.get('format') == 'simple-v1':
        result = doc.get('ai_result') or {}
        if result.get('probability_percent') is None or result.get('targets_status') != 'ready':
            raise HTTPException(422, '患病概率和靶点分析就绪后可完成报告，也可先保存草稿')
        return
    if doc.get('case_type', 'unselected') == 'unselected' or not doc.get('decision_basis', '').strip():
        raise HTTPException(422, '请选择报告情况并填写医生决策依据')
    for key, label in [('examination_item', '检查项目'), ('findings', '影像所见'), ('impression', '诊断意见')]:
        if not doc.get(key, '').strip():
            raise HTTPException(422, f'请填写{label}')


def change_report(db, exam, report, payload: Edit, user):
    if (exam.workflow or {}).get('archived_report_id'):
        raise HTTPException(409, '检查已归档，报告不可修改')
    if payload.action in {'submit', 'finalize', 'approve'} and db.scalar(select(ImportJob.id).where(
        ImportJob.examination_id == exam.id, ImportJob.status.in_(['uploading', 'queued', 'parsing', 'converting'])).limit(1)):
        raise HTTPException(409, '影像正在导入，请完成后再完成报告')
    if payload.revision != (report.revision if report else (exam.workflow or {}).get('report_reset', {}).get('revision', 0)):
        raise HTTPException(409, '报告已被他人更新，请重新加载后再操作')
    if report is None:
        if payload.action not in {'save', 'submit', 'finalize'}:
            raise HTTPException(409, '请先保存报告草稿')
        report = Report(patient_id=exam.patient_id, examination_id=exam.id, status='draft',
                        summary='', risk_level='unknown', document={}, history=[], revision=payload.revision, created_by=user.id)
        db.add(report)
    doc = deepcopy(report.document or {})
    stamp = now().isoformat() + 'Z'
    actor = {'id': user.id, 'name': user.display_name, 'at': stamp}
    previous = {'status': report.status, 'document': deepcopy(doc), 'summary': report.summary, 'risk_level': report.risk_level}
    if payload.action in {'save', 'submit', 'finalize'}:
        if report.status not in {'draft', 'returned', 'pending_review'} or payload.document is None:
            raise HTTPException(409, '请先点击继续编辑，再修改已完成的报告')
        doc.update(payload.document.model_dump(exclude={'analysis_evidence', 'analysis_snapshot_token'}))
        from .ai_draft import build_draft, report_evidence_current
        generated = build_draft(db, exam)
        if (doc.get('ai_result') or {}).get('mode') == 'demo' and not doc.get('ai_demo'):
            doc.pop('ai_result', None)
        supplied_evidence = payload.document.analysis_evidence
        if doc.get('format') == 'simple-v1':
            if payload.document.analysis_snapshot_token != generated.get('snapshot_token'):
                raise HTTPException(409, '本次检查的结果已变化，请刷新报告后再保存')
            doc['analysis_evidence'] = generated['evidence']
            doc['analysis_snapshot_token'] = generated['snapshot_token']
            doc['hotspot_revision'] = generated['evidence']['hotspot_revision'] or ''
            doc['ai_result'] = generated
        elif supplied_evidence is not None:
            recorded = supplied_evidence.model_dump()
            if not any(recorded.values()) or recorded != generated['evidence']:
                raise HTTPException(409, '引用的分析结果已更新，请重新引用当前分析结果')
            token = payload.document.analysis_snapshot_token
            prior = (report.document or {})
            refresh = (not doc.get('ai_result') or prior.get('analysis_evidence') != recorded
                       or bool(token and token != prior.get('analysis_snapshot_token')))
            if refresh and token and token != generated.get('snapshot_token'):
                raise HTTPException(409, '引用的靶点位置已更新，请重新引用当前热力图与靶点')
            doc['analysis_evidence'] = recorded
            doc['hotspot_revision'] = recorded['hotspot_revision'] or ''
            if refresh:
                doc['ai_result'] = generated
                doc['analysis_snapshot_token'] = generated.get('snapshot_token', '')
        elif doc.get('analysis_evidence'):
            # Existing linked text cannot silently shed its source relationship.
            if not report_evidence_current(db, exam, report):
                raise HTTPException(409, '报告引用的分析结果已失效，请重新引用当前分析与靶点')
        elif doc.get('hotspot_revision'):
            raise HTTPException(409, '请重新引用当前分析与靶点，以记录完整的分析版本')
        if payload.action in {'submit', 'finalize'}:
            validate_completion(doc)
        if not doc.get('department'):
            doc['department'] = getattr(user, 'department', '')
        if not doc.get('facility'):
            doc['facility'] = getattr(user, 'facility', '') or os.getenv('PDS_REPORT_FACILITY', '')
        doc.update(patient=context(db, exam), author=actor)
        doc.pop('reviewer', None)
        doc.pop('finalized', None)
        if payload.action in {'submit', 'finalize'}:
            doc['finalized'] = actor
        report.status = 'confirmed' if payload.action in {'submit', 'finalize'} else 'draft'
        report.summary = doc['impression']
        report.risk_level = payload.risk_level
    elif payload.action == 'approve':
        if report.status != 'pending_review':
            raise HTTPException(409, '该旧流程报告当前不能完成')
        from .ai_draft import report_evidence_current
        if not report_evidence_current(db, exam, report):
            raise HTTPException(409, '报告引用的分析结果已失效，请重新引用当前分析与靶点')
        validate_completion(doc)
        report.status = 'confirmed'
        doc['finalized'] = actor
    else:
        expected = 'pending_review' if payload.action == 'return' else 'confirmed'
        if report.status != expected:
            raise HTTPException(409, '报告状态不允许此操作')
        report.status = 'returned' if payload.action == 'return' else 'draft'
        doc.pop('reviewer', None)
        doc.pop('finalized', None)
    report.document = doc
    report.revision += 1
    report.updated_at = now()
    report.history = [*(report.history or []), {'revision': report.revision, 'action': payload.action,
                      'actor': actor, 'reason': payload.reason.strip(), 'before': previous,
                      'after': {'status': report.status, 'document': deepcopy(doc), 'risk_level': report.risk_level}}]
    return report


@router.post('/examinations/{eid}/clinical-report')
def edit_report(eid: int, payload: Edit, request: Request, user=Depends(clinical), db=Depends(db_session)):
    exam = examination(db, eid, True)
    from app.modules.analysis.service import ensure_analysis_idle
    ensure_analysis_idle(db, eid)
    report = change_report(db, exam, current_report(db, exam), payload, user)
    audit(db, request, user, '报告:' + payload.action, exam.exam_number, f'版本 {report.revision}')
    db.commit()
    return view(db, exam, report, user)


@router.get('/examinations/{eid}/clinical-report/pdf')
def export_pdf(eid: int, request: Request, revision: int = Query(..., ge=0), audience: Literal['doctor', 'patient'] = 'doctor', user=Depends(clinical), db=Depends(db_session)):
    exam = examination(db, eid)
    report = current_report(db, exam)
    if report is None:
        raise HTTPException(404, '请先保存报告')
    if revision != report.revision:
        raise HTTPException(409, '报告已更新，请刷新后再导出')
    from .ai_draft import report_evidence_current
    if not report_evidence_current(db, exam, report):
        raise HTTPException(409, '报告引用的分析结果已失效，请重新编辑并确认')
    from .pdf import render_report
    images = []
    linked = (report.document or {}).get('analysis_evidence')
    if linked and linked.get('hotspot_revision'):
        from app.modules.analysis.hotspots import preview, result_current
        from .ai_draft import report_hotspot_revision
        hotspots = result_current(db, exam)
        if report_hotspot_revision(hotspots) != linked['hotspot_revision']:
            raise HTTPException(409, '报告引用的摄取图已更新，请重新引用当前结果')
        if hotspots.get('display_mode') == 'heatmap':
            snapshot = (report.document or {}).get('ai_result') or {}
            saved_map = snapshot.get('heatmap') or {}
            saved_targets = [entry for entry in snapshot.get('targets', []) if entry.get('included', True)]
            displayed = saved_targets[:4] if audience == 'doctor' else []
            for target in displayed or [None]:
                layer = int(target['slice'] if target else saved_map.get('default_slice', hotspots.get('default_slice', 0)))
                image = {'display_mode': 'heatmap', 'slice': layer,
                    'heatmap_range': saved_map.get('range', hotspots.get('heatmap_range')),
                    'empty_signal': saved_map.get('empty_signal', bool(hotspots.get('empty_signal')))}
                # Always begin without current markers: derived positions can be
                # added later without altering this report's saved snapshot.
                png = preview(eid, layer, hotspots['revision'], .5, '', user, db, markers=False).body
                if target:
                    from io import BytesIO
                    import numpy as np
                    from PIL import Image
                    from app.modules.analysis.heatmap_targets import render_target_markers
                    size = saved_map.get('size') or hotspots.get('mri_size')
                    if not size or len(size) != 3 or any(item <= 0 for item in size):
                        raise HTTPException(409, '靶点的影像尺寸缺失，请重新引用当前热力图与靶点')
                    with Image.open(BytesIO(png)) as decoded:
                        rgb = np.asarray(decoded.convert('RGB'))
                        scale = [decoded.width / size[0], decoded.height / size[1]]
                    scaled = [{**entry, 'mri_index': [(entry['mri_index'][0] + .5) * scale[0] - .5,
                        (entry['mri_index'][1] + .5) * scale[1] - .5, entry['mri_index'][2]]} for entry in saved_targets]
                    marked = render_target_markers(rgb, scaled, layer, target['id'])
                    output = BytesIO(); Image.fromarray(marked).save(output, format='PNG')
                    png = output.getvalue(); image['target_id'] = target['id']
                images.append((image, png))
        else:
            for target in [item for item in hotspots['candidates'] if item.get('included')][:4]:
                images.append((target, preview(eid, target['slice'], hotspots['revision'], .5, target['id'], user, db).body))
    payload = render_report(view(db, exam, report), audience=audience, target_images=images)
    audit(db, request, user, '导出报告PDF', exam.exam_number, f'版本 {report.revision}')
    db.commit()
    return Response(payload, media_type='application/pdf', headers={
        'Content-Disposition': f'attachment; filename="report-{eid}-{audience}-v{report.revision}.pdf"', 'Cache-Control': 'no-store'})
