import csv
import io
from fastapi import APIRouter
from fastapi import Depends
from fastapi import HTTPException
from fastapi import Query
from fastapi import Request
from pydantic import ValidationError
from sqlalchemy import String
from sqlalchemy import cast
from sqlalchemy import func
from sqlalchemy import or_
from sqlalchemy import select
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from app.models import AuditLog
from app.models import AnalysisJob
from app.models import Examination
from app.models import ImportJob
from app.models import Patient
from app.models import Report
from app.models import User
from app.modules.accounts.schemas import DoctorImportInput
from app.modules.accounts.schemas import DoctorImportBatchInput
from app.modules.accounts.schemas import DoctorInput
from app.modules.accounts.schemas import DoctorResetPasswordInput
from app.modules.accounts.schemas import DoctorStatusInput
from app.modules.accounts.schemas import UserOutput
from app.core.security import audit
from app.core.security import db_session
from app.core.security import hash_password
from app.core.security import require_roles
from app.core.security import revoke_sessions
from .login_restrictions import account_restriction, clear_account_failures

router = APIRouter(prefix="/admin/doctors", tags=["医生管理"])
administrator = require_roles("admin")
CSV_HEADERS = {"账号": "username", "姓名": "display_name", "科室": "department", "初始密码": "temporary_password"}


def new_doctor(payload: DoctorInput):
    return User(username=payload.username, display_name=payload.display_name, department=payload.department, facility=payload.facility, roles=["doctor"], active=True, must_change_password=True, password_hash=hash_password(payload.temporary_password))


def _get_doctor(db: Session, doctor_id: int) -> User:
    doctor = db.get(User, doctor_id)
    if doctor is None or "doctor" not in (doctor.roles or []):
        raise HTTPException(404, "医生账号不存在")
    return doctor


@router.get("", dependencies=[Depends(administrator)])
def list_doctors(q: str = Query("", max_length=80), page: int = Query(1, ge=1), page_size: int = Query(10, ge=1, le=100), db: Session = Depends(db_session)):
    # 角色存在 JSON 列里，转成文本后按子串匹配，避免依赖特定数据库的 JSON 操作符。
    conditions = [cast(User.roles, String).contains('"doctor"')]
    if q.strip():
        conditions.append(or_(User.username.contains(q.strip().lower(), autoescape=True), User.display_name.contains(q.strip(), autoescape=True), User.department.contains(q.strip(), autoescape=True)))
    total = db.scalar(select(func.count()).select_from(User).where(*conditions))
    users = db.scalars(select(User).where(*conditions).order_by(User.created_at.desc(), User.id.desc()).offset((page - 1) * page_size).limit(page_size)).all()
    return {"items": [{**UserOutput.model_validate(user).model_dump(), **account_restriction(db, user.username)} for user in users], "total": total}


@router.post("", status_code=201, response_model=UserOutput)
def create_doctor(payload: DoctorInput, request: Request, user: User = Depends(administrator), db: Session = Depends(db_session)):
    doctor = new_doctor(payload)
    db.add(doctor)
    try:
        db.flush()
        audit(db, request, user, "创建医生账号", doctor.username)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "账号已存在，请更换账号") from None
    return doctor


MAX_CSV_BYTES = 10 * 1024 * 1024
MAX_CSV_ROWS = 5000
IMPORT_BATCH_ROWS = 50


def preview_csv(content: str, db: Session, *, max_rows: int = MAX_CSV_ROWS, line_offset: int = 0):
    if len(content.encode("utf-8")) > MAX_CSV_BYTES:
        raise HTTPException(422, "CSV 文件不能超过 10 MiB")
    reader = csv.DictReader(io.StringIO(content.lstrip("\ufeff"), newline=""), strict=True)
    try:
        headers = [header.strip() for header in reader.fieldnames or []]
        if len(headers) != 4 or set(headers) != set(CSV_HEADERS):
            raise HTTPException(422, "请使用模板，CSV 必须包含且仅包含：账号、姓名、科室、初始密码")
        reader.fieldnames = headers
        rows, payloads, seen = [], [], set()
        for raw in reader:
            if len(rows) >= max_rows:
                raise HTTPException(422, f"最多允许 {max_rows} 行；大文件请在预览后分批导入")
            errors = []
            payload = None
            if None in raw or any(raw.get(header) is None for header in headers):
                errors.append("列数不正确，请按模板填写")
            else:
                try:
                    payload = DoctorInput(**{field: raw[header] for header, field in CSV_HEADERS.items()})
                except ValidationError as exc:
                    labels = {field: header for header, field in CSV_HEADERS.items()}
                    for error in exc.errors():
                        label = labels.get(error["loc"][0], "数据")
                        message = str(error["msg"]).removeprefix("Value error, ")
                        if error["type"] == "string_pattern_mismatch":
                            message = "须以字母开头，3–32 位，仅允许字母、数字、点、下划线和短横线"
                        elif error["type"] == "string_too_short":
                            message = "不能为空"
                        elif error["type"] == "string_too_long":
                            message = "长度超出限制"
                        errors.append(f"{label}：{message}")
            username = (raw.get("账号") or "").strip().lower()
            if username in seen:
                errors.append("文件内账号重复")
            seen.add(username)
            rows.append({"row_number": reader.line_num + line_offset, "username": username[:72], "display_name": (raw.get("姓名") or "").strip()[:72], "department": (raw.get("科室") or "").strip()[:100], "errors": errors})
            payloads.append(payload)
    except csv.Error:
        raise HTTPException(422, "CSV 格式异常，请检查引号、分隔符或重新另存为 UTF-8 CSV") from None
    if not rows:
        raise HTTPException(422, "CSV 中没有医生数据")
    existing = set()
    names = list(seen)
    for start in range(0, len(names), 500):
        existing.update(db.scalars(select(User.username).where(User.username.in_(names[start:start + 500]))))
    for row in rows:
        if row["username"] in existing:
            row["errors"].append("账号已存在于系统中")
        row["valid"] = not row["errors"]
    valid_count = sum(row["valid"] for row in rows)
    return {"rows": rows, "total": len(rows), "valid_count": valid_count, "invalid_count": len(rows) - valid_count}, payloads


@router.post("/import/preview")
def preview_import(payload: DoctorImportInput, _user: User = Depends(administrator), db: Session = Depends(db_session)):
    preview, _ = preview_csv(payload.content, db)
    return preview


@router.post("/import", status_code=201)
def import_doctors(payload: DoctorImportBatchInput, request: Request, user: User = Depends(administrator), db: Session = Depends(db_session)):
    # Bound work even if a caller bypasses the browser's 50-row batching.
    preview, inputs = preview_csv(payload.content, db, max_rows=IMPORT_BATCH_ROWS, line_offset=payload.line_offset)
    db.commit()  # Finish validation reads before the expensive password hashing.
    prepared = [(row, new_doctor(item)) for row, item in zip(preview["rows"], inputs) if row["valid"]]
    created = 0
    for row, doctor in prepared:
        try:
            with db.begin_nested():
                db.add(doctor)
                db.flush()
                audit(db, request, user, "批量创建医生账号", doctor.username)
            row["created"] = True
            created += 1
        except IntegrityError:
            row["valid"] = False
            row["errors"].append("账号已被其他操作创建，未重复写入")
    db.commit()
    return {"created_count": created, "failed_count": preview["total"] - created, "rows": preview["rows"]}


@router.patch("/{doctor_id}/status", response_model=UserOutput)
def set_doctor_status(doctor_id: int, payload: DoctorStatusInput, request: Request, user: User = Depends(administrator), db: Session = Depends(db_session)):
    """启用 / 停用医生账号。停用会立即注销其全部会话，无法再登录。"""
    doctor = _get_doctor(db, doctor_id)
    if doctor.id == user.id:
        raise HTTPException(400, "不能停用自己的账号")
    doctor.active = payload.active
    if not payload.active:
        revoke_sessions(db, doctor.id)
    audit(db, request, user, "停用医生账号" if not payload.active else "启用医生账号", doctor.username, f"active={payload.active}")
    db.commit()
    return doctor


@router.post("/{doctor_id}/reset-password", response_model=UserOutput)
def reset_doctor_password(doctor_id: int, payload: DoctorResetPasswordInput, request: Request, user: User = Depends(administrator), db: Session = Depends(db_session)):
    """管理员重置医生密码，并强制其下次登录时修改。"""
    doctor = _get_doctor(db, doctor_id)
    doctor.password_hash = hash_password(payload.temporary_password)
    doctor.must_change_password = True
    clear_account_failures(db, doctor.username)
    revoke_sessions(db, doctor.id)
    audit(db, request, user, "重置医生密码", doctor.username, "已注销全部会话，下次登录需修改密码")
    db.commit()
    return doctor


@router.post('/{doctor_id}/unlock')
def unlock_doctor(doctor_id: int, request: Request, user: User = Depends(administrator), db: Session = Depends(db_session)):
    doctor = _get_doctor(db, doctor_id)
    cleared = clear_account_failures(db, doctor.username)
    audit(db, request, user, '解除医生登录限制', doctor.username, f'清除 {cleared} 条失败记录；密码、启停状态和现有会话保持不变')
    db.commit()
    return {'ok': True, **account_restriction(db, doctor.username)}


@router.delete("/{doctor_id}", status_code=200)
def delete_doctor(doctor_id: int, request: Request, user: User = Depends(administrator), db: Session = Depends(db_session)):
    """删除医生账号。名下患者、检查等业务数据保留（created_by 置空），仅移除账号本身。"""
    doctor = _get_doctor(db, doctor_id)
    if doctor.id == user.id:
        raise HTTPException(400, "不能删除自己的账号")
    username = doctor.username
    revoke_sessions(db, doctor.id)
    # 将指向该账号的外键置空，保留业务数据（created_by / actor_id 均可空）
    for model in (Patient, Examination, AnalysisJob, Report, ImportJob):
        db.execute(update(model).where(model.created_by == doctor.id).values(created_by=None))
    db.execute(update(AuditLog).where(AuditLog.actor_id == doctor.id).values(actor_id=None))
    db.delete(doctor)
    audit(db, request, user, "删除医生账号", username, "名下数据已保留，创建人置空")
    db.commit()
    return {"ok": True}
