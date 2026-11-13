"""影像存储卷（Volume）管理接口：查看与登记新的数据存储位置。

影像文件按 ``volume_id + relative_path`` 组织，真实磁盘位置由 volumes.json 注册表映射。
管理员可在此登记新的存储卷（如扩容到其他磁盘 / 网络盘），无需改代码与数据库结构。
"""
import re
import tempfile
from pathlib import Path

from fastapi import APIRouter
from fastapi import Depends
from fastapi import HTTPException
from fastapi import Request
from pydantic import BaseModel
from pydantic import Field
from pydantic import field_validator
from sqlalchemy.orm import Session

from app.core import storage
from app.models import User
from app.core.security import audit
from app.core.security import db_session
from app.core.security import require_roles

router = APIRouter(prefix="/admin/storage", tags=["存储卷管理"])
administrator = require_roles("admin")


class VolumeCreateInput(BaseModel):
    volume_id: str = Field(min_length=1, max_length=20)
    root: str = Field(min_length=1, max_length=500)
    label: str = Field("", max_length=80)

    @field_validator("volume_id")
    @classmethod
    def check_volume_id(cls, value):
        value = value.strip()
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,19}", value):
            raise ValueError("卷 ID 须以字母或数字开头，仅含字母、数字、下划线和短横线")
        return value

    @field_validator("root")
    @classmethod
    def check_root(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("存储路径不能为空")
        return value

    @field_validator("label", mode="before")
    @classmethod
    def trim_label(cls, value):
        return value.strip() if isinstance(value, str) else value


def _volume_view(volume_id: str, entry: dict) -> dict:
    root = Path(entry["root"])
    try:
        free = storage.disk_free_bytes(root)
    except Exception:
        free = None
    return {
        "id": volume_id,
        "root": str(root),
        "label": entry.get("label", ""),
        "disk_free_bytes": free,
    }


@router.get("/volumes")
def list_volumes(_user: User = Depends(administrator)):
    """列出所有存储卷及其磁盘可用空间。"""
    try:
        volumes = storage.load_volumes()
    except storage.StorageError as error:
        raise HTTPException(500, str(error)) from error
    items = [_volume_view(vid, entry) for vid, entry in volumes.items()]
    # 默认卷（v01）排最前
    items.sort(key=lambda item: (item["id"] != "v01", item["id"]))
    return {"items": items}


@router.post("/volumes", status_code=201)
def create_volume(payload: VolumeCreateInput, request: Request, user: User = Depends(administrator), db: Session = Depends(db_session)):
    """登记一个新的存储卷。root 需为已存在且可写的目录。"""
    root = Path(payload.root).expanduser().resolve()
    if payload.volume_id == "v01":
        raise HTTPException(400, "v01 为默认卷，不能重复登记")
    existing = storage.load_volumes()
    if payload.volume_id in existing:
        raise HTTPException(409, f"存储卷 {payload.volume_id} 已存在")
    if not root.exists() or not root.is_dir():
        raise HTTPException(400, "存储路径不存在或不是目录")
    # 可写性自检：尝试创建并删除一个探测目录
    try:
        with tempfile.TemporaryDirectory(prefix=".pds_probe_", dir=root) as probe:
            (Path(probe) / "w").write_text("ok", encoding="utf-8")
    except OSError as error:
        raise HTTPException(400, f"存储路径不可写：{error}") from error
    try:
        storage.register_volume(payload.volume_id, str(root), payload.label or payload.volume_id)
    except storage.StorageError as error:
        raise HTTPException(400, str(error)) from error
    audit(db, request, user, "新增存储卷", payload.volume_id, str(root))
    db.commit()
    return _volume_view(payload.volume_id, {"root": str(root), "label": payload.label or payload.volume_id})
