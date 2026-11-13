import secrets
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from app.models import Patient, Report, ModelVersion, now
from app.core.security import audit, db_session, require_roles
from .schemas import ModelVersionInput

router = APIRouter(tags=["模型版本"])
clinical = require_roles("doctor", "admin")
administrator = require_roles("admin")

@router.get("/model-versions")
def list_model_versions(stage: str = Query("", pattern="^(staging|production|retired)?$"), user=Depends(clinical), db: Session = Depends(db_session)):
    conditions = [ModelVersion.stage == stage] if stage else []
    versions = db.scalars(select(ModelVersion).where(*conditions).order_by(ModelVersion.created_at.desc(), ModelVersion.id.desc())).all()
    return {"items": [{"id": v.id, "name": v.name, "version": v.version, "modality": v.modality, "stage": v.stage, "metrics": v.metrics or {}, "checksum": v.checksum, "created_at": v.created_at} for v in versions]}


@router.post("/model-versions", status_code=201)
def create_model_version(payload: ModelVersionInput, request: Request, user=Depends(administrator), db: Session = Depends(db_session)):
    version = ModelVersion(name=payload.name, version=payload.version, modality=payload.modality, stage=payload.stage, metrics=payload.metrics, checksum=payload.checksum, created_at=now())
    db.add(version)
    try:
        db.flush()
        audit(db, request, user, "登记模型版本", f"{payload.name} {payload.version}")
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "该模型的此版本已登记")
    return {"id": version.id, "name": version.name, "version": version.version, "stage": version.stage}


