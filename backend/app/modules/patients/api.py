from uuid import uuid4
from fastapi import APIRouter
from fastapi import Depends
from fastapi import HTTPException
from fastapi import Query
from fastapi import Request
from sqlalchemy import func
from sqlalchemy import or_
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from app.models import Examination
from app.models import ImagingSeries
from app.models import ImagingStudy
from app.models import Patient
from app.models import User
from app.models import now
from app.modules.patients.schemas import ExaminationInput
from app.modules.patients.schemas import PatientInput
from app.modules.patients.schemas import PatientUpdate, DeleteInput
from app.modules.patients.records import patient_revision, plan_deletion, check_deletion, deletion_paths, delete_records, clean_paths
from app.core.security import audit
from app.core.security import db_session
from app.core.security import require_roles

router = APIRouter(prefix="/patients", tags=["患者与检查"])
clinical_user = require_roles("doctor", "admin")


def patient_output(patient: Patient, exam_count=0, last_exam_date=None):
    return {"id": patient.id, "patient_number": patient.patient_number, "name": patient.name, "sex": patient.sex, "age": patient.age, "phone": patient.phone, "notes": patient.notes, "exam_count": exam_count, "last_exam_date": last_exam_date, "created_at": patient.created_at, "updated_at": patient.updated_at, "revision": patient_revision(patient)}


def examination_output(exam: Examination, status: str = "pending_import"):
    return {"id": exam.id, "exam_number": exam.exam_number, "patient_id": exam.patient_id, "exam_date": exam.exam_date, "modalities": exam.modalities, "doctor": exam.doctor, "notes": exam.notes, "status": status, "created_at": exam.created_at}


def get_patient(db: Session, patient_id: int, lock: bool = False):
    query = select(Patient).where(Patient.id == patient_id)
    patient = db.scalar(query.with_for_update() if lock else query)
    if patient is None:
        raise HTTPException(404, "患者不存在")
    return patient


@router.get("", dependencies=[Depends(clinical_user)])
def list_patients(q: str = Query("", max_length=80), page: int = Query(1, ge=1), page_size: int = Query(10, ge=1, le=100), db: Session = Depends(db_session)):
    conditions = [or_(Patient.name.contains(q.strip(), autoescape=True), Patient.patient_number.contains(q.strip(), autoescape=True))] if q.strip() else []
    total = db.scalar(select(func.count()).select_from(Patient).where(*conditions))
    totals = select(Examination.patient_id, func.count().label("exam_count"), func.max(Examination.exam_date).label("last_exam_date")).group_by(Examination.patient_id).subquery()
    rows = db.execute(select(Patient, totals.c.exam_count, totals.c.last_exam_date).outerjoin(totals, totals.c.patient_id == Patient.id).where(*conditions).order_by(Patient.updated_at.desc(), Patient.id.desc()).offset((page - 1) * page_size).limit(page_size)).all()
    return {"items": [patient_output(patient, count or 0, last_date) for patient, count, last_date in rows], "total": total}


@router.post("", status_code=201)
def create_patient(payload: PatientInput, request: Request, user: User = Depends(clinical_user), db: Session = Depends(db_session)):
    values = payload.model_dump()
    values["patient_number"] = payload.patient_number or f"PT-{now():%Y%m%d}-{uuid4().hex[:8].upper()}"
    patient = Patient(**values, created_by=user.id)
    db.add(patient)
    try:
        db.flush()
        audit(db, request, user, "新增患者", patient.patient_number)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "患者编号已存在，请打开已有患者或更换编号") from None
    db.refresh(patient)
    return patient_output(patient)


@router.get("/{patient_id}", dependencies=[Depends(clinical_user)])
def patient_detail(patient_id: int, db: Session = Depends(db_session)):
    patient = get_patient(db, patient_id)
    count, last_date = db.execute(select(func.count(Examination.id), func.max(Examination.exam_date)).where(Examination.patient_id == patient_id)).one()
    return patient_output(patient, count, last_date)


@router.patch("/{patient_id}")
def update_patient(patient_id: int, payload: PatientUpdate, request: Request, user: User = Depends(clinical_user), db: Session = Depends(db_session)):
    patient = get_patient(db, patient_id, lock=True)
    if patient_revision(patient) != payload.expected_revision:
        raise HTTPException(409, "患者资料已被其他操作更新，请重新加载后再编辑")
    changed = []
    for field, value in payload.model_dump(exclude={"expected_revision"}, exclude_unset=True).items():
        if getattr(patient, field) != value:
            changed.append(field)
            setattr(patient, field, value)
    if changed:
        patient.updated_at = now()
        audit(db, request, user, "修改患者资料", patient.patient_number, "修改字段：" + ", ".join(changed))
    db.commit()
    db.refresh(patient)
    count, last_date = db.execute(select(func.count(Examination.id), func.max(Examination.exam_date)).where(Examination.patient_id == patient_id)).one()
    return patient_output(patient, count, last_date)


@router.get("/{patient_id}/deletion-preview", dependencies=[Depends(clinical_user)])
def patient_deletion_preview(patient_id: int, db: Session = Depends(db_session)):
    patient = get_patient(db, patient_id)
    exams = list(db.scalars(select(Examination).where(Examination.patient_id == patient_id).order_by(Examination.id)))
    return plan_deletion(db, patient, exams, whole_patient=True)


@router.delete("/{patient_id}")
def delete_patient(patient_id: int, payload: DeleteInput, request: Request, user: User = Depends(clinical_user), db: Session = Depends(db_session)):
    patient = get_patient(db, patient_id, lock=True)
    exams = list(db.scalars(select(Examination).where(Examination.patient_id == patient_id).order_by(Examination.id).with_for_update()))
    plan = plan_deletion(db, patient, exams, whole_patient=True)
    check_deletion(plan, payload.expected_revision)
    paths, failures = deletion_paths(patient_id, exams, whole_patient=True)
    patient_no = patient.patient_number
    delete_records(db, patient_id, exams, whole_patient=True)
    audit(db, request, user, "删除患者", patient_no, str(plan["counts"]))
    db.commit()
    cleaned = clean_paths(paths, failures)
    if not cleaned:
        audit(db, request, user, "患者文件清理未完成", patient_no, "记录已删除，部分存储目录需管理员清理")
        db.commit()
    return {"ok": True, "disk_cleaned": cleaned, "counts": plan["counts"]}


@router.get("/{patient_id}/examinations", dependencies=[Depends(clinical_user)])
def list_examinations(patient_id: int, page: int = Query(1, ge=1), page_size: int = Query(10, ge=1, le=100), db: Session = Depends(db_session)):
    get_patient(db, patient_id)
    condition = Examination.patient_id == patient_id
    total = db.scalar(select(func.count()).select_from(Examination).where(condition))
    rows = db.scalars(select(Examination).where(condition).order_by(Examination.exam_date.desc(), Examination.id.desc()).offset((page - 1) * page_size).limit(page_size)).all()
    # 计算每个检查的影像状态：无序列=待导入；有未确认序列=待核查；全部确认=已核查
    statuses = _examination_statuses(db, [e.id for e in rows])
    from app.modules.analysis.workflow import state
    return {"items": [{**examination_output(exam, statuses.get(exam.id, "pending_import")), 'workflow_status': state(db, exam)['status_label']} for exam in rows], "total": total}


def _examination_statuses(db: Session, exam_ids: list[int]) -> dict[int, str]:
    """按检查批量计算影像核查状态，避免 N+1 查询。"""
    if not exam_ids:
        return {}
    stats = db.execute(
        select(
            ImagingStudy.examination_id,
            func.count(ImagingSeries.id),
            func.sum(func.if_(ImagingSeries.review_status == "confirmed", 1, 0)),
        )
        .join(ImagingSeries, ImagingSeries.study_id == ImagingStudy.id)
        .where(ImagingStudy.examination_id.in_(exam_ids))
        .group_by(ImagingStudy.examination_id)
    ).all()
    result: dict[int, str] = {}
    for exam_id, series_count, confirmed_count in stats:
        series_count = int(series_count or 0)
        confirmed_count = int(confirmed_count or 0)
        if series_count == 0:
            result[exam_id] = "pending_import"
        elif confirmed_count >= series_count:
            result[exam_id] = "confirmed"
        else:
            result[exam_id] = "pending_review"
    # 没有影像记录的检查视为待导入
    for eid in exam_ids:
        result.setdefault(eid, "pending_import")
    return result


@router.get("/{patient_id}/examinations/{examination_id}", dependencies=[Depends(clinical_user)])
def examination_detail(patient_id: int, examination_id: int, db: Session = Depends(db_session)):
    get_patient(db, patient_id)
    exam = db.get(Examination, examination_id)
    if exam is None or exam.patient_id != patient_id:
        raise HTTPException(404, "检查记录不存在")
    return examination_output(exam, _examination_statuses(db, [exam.id])[exam.id])


@router.post("/{patient_id}/examinations", status_code=201)
def create_examination(patient_id: int, payload: ExaminationInput, request: Request, user: User = Depends(clinical_user), db: Session = Depends(db_session)):
    patient = get_patient(db, patient_id, lock=True)
    exam = Examination(**payload.model_dump(), patient_id=patient_id, exam_number=f"EX-{now():%Y%m%d}-{uuid4().hex[:12].upper()}", doctor=user.display_name, created_by=user.id)
    patient.updated_at = now()
    db.add(exam)
    db.flush()
    audit(db, request, user, "新建检查", exam.exam_number, f"患者编号：{patient.patient_number}")
    db.commit()
    return examination_output(exam)


@router.get("/{patient_id}/examinations/{examination_id}/deletion-preview", dependencies=[Depends(clinical_user)])
def examination_deletion_preview(patient_id: int, examination_id: int, db: Session = Depends(db_session)):
    patient = get_patient(db, patient_id)
    exam = db.get(Examination, examination_id)
    if exam is None or exam.patient_id != patient_id:
        raise HTTPException(404, "检查记录不存在")
    return plan_deletion(db, patient, [exam], whole_patient=False)


@router.delete("/{patient_id}/examinations/{examination_id}")
def delete_examination(patient_id: int, examination_id: int, payload: DeleteInput, request: Request, user: User = Depends(clinical_user), db: Session = Depends(db_session)):
    patient = get_patient(db, patient_id, lock=True)
    exam = db.scalar(select(Examination).where(Examination.id == examination_id).with_for_update())
    if exam is None or exam.patient_id != patient_id:
        raise HTTPException(404, "检查记录不存在")
    plan = plan_deletion(db, patient, [exam], whole_patient=False)
    check_deletion(plan, payload.expected_revision)
    paths, failures = deletion_paths(patient_id, [exam], whole_patient=False)
    exam_no = exam.exam_number
    delete_records(db, patient_id, [exam], whole_patient=False)
    patient.updated_at = now()
    audit(db, request, user, "删除检查", exam_no, f"患者编号：{patient.patient_number}；{plan['counts']}")
    db.commit()
    cleaned = clean_paths(paths, failures)
    if not cleaned:
        audit(db, request, user, "检查文件清理未完成", exam_no, "记录已删除，部分存储目录需管理员清理")
        db.commit()
    return {"ok": True, "disk_cleaned": cleaned, "counts": plan["counts"]}
