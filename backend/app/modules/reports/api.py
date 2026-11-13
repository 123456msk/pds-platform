import secrets
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from app.models import Patient, Report, ModelVersion, now
from app.core.security import audit, db_session, require_roles

router = APIRouter(tags=["报告"])
clinical = require_roles("doctor", "admin")
administrator = require_roles("admin")

def report_view(report: Report, patient_name: str = "") -> dict:
    return {
        "id": report.id, "job_id": report.job_id, "patient_id": report.patient_id, "patient_name": patient_name,
        "examination_id": report.examination_id, "model_version_id": report.model_version_id,
        "status": report.status, "risk_level": report.risk_level, "summary": report.summary,
        "findings": report.findings or [], "created_at": report.created_at, "updated_at": report.updated_at,
    }


@router.get("/reports")
def list_reports(patient_id: int | None = Query(None, gt=0), risk_level: str = Query("", pattern="^(low|medium|high|unknown)?$"), page: int = Query(1, ge=1), page_size: int = Query(10, ge=1, le=100), user=Depends(clinical), db: Session = Depends(db_session)):
    conditions = []
    if patient_id:
        conditions.append(Report.patient_id == patient_id)
    if risk_level:
        conditions.append(Report.risk_level == risk_level)
    total = db.scalar(select(func.count()).select_from(Report).where(*conditions))
    rows = db.execute(select(Report, Patient.name).join(Patient, Report.patient_id == Patient.id, isouter=True).where(*conditions).order_by(Report.created_at.desc(), Report.id.desc()).offset((page - 1) * page_size).limit(page_size)).all()
    return {"items": [report_view(report, name or "") for report, name in rows], "total": total}


@router.get("/reports/{report_id}")
def get_report(report_id: int, user=Depends(clinical), db: Session = Depends(db_session)):
    report = db.get(Report, report_id)
    if report is None:
        raise HTTPException(404, "报告不存在")
    patient = db.get(Patient, report.patient_id)
    return report_view(report, patient.name if patient else "")


