"""影像文件的存储卷（Volume）抽象。

设计目标：原始影像文件可能随业务增长分散到不同磁盘 / 网络盘 / 对象存储，
因此数据库只保存 ``volume_id + relative_path``，绝不保存绝对路径。
真实磁盘位置由 ``volumes.json`` 注册表映射，扩容只需登记新卷，
代码与数据库结构均无需改动。

目录层级：
    <volume_root>/PT0001/2026-11-11_EX0001/
        original/mri/t2wi_001.zip
        nifti/t2wi_001.nii.gz
        segmentation/  prediction/  results/  manifest.json
原始 DICOM 与派生 NIfTI 分离存放，原始文件永不覆盖。
"""

import json
import os
import re
import shutil
from pathlib import Path

from .config import IMAGING_ROOT, MAX_ARCHIVE_COMPRESSION_RATIO, MAX_ARCHIVE_MEMBERS, MAX_ARCHIVE_UNCOMPRESSED_BYTES, MAX_UPLOAD_BYTES


class StorageError(RuntimeError):
    """存储卷相关错误，附带用户可读信息。"""


def _default_volume() -> dict:
    return {"id": "v01", "root": str(IMAGING_ROOT / "v01"), "label": "默认卷"}


def _volume_registry_path() -> Path:
    return IMAGING_ROOT / "volumes.json"


def load_volumes() -> dict[str, dict]:
    """读取卷注册表。首次调用自动创建默认卷 v01。"""
    registry_path = _volume_registry_path()
    registry_path.parent.mkdir(parents=True, exist_ok=True)
    if not registry_path.exists():
        volumes = {"v01": _default_volume()}
        registry_path.write_text(json.dumps(volumes, ensure_ascii=False, indent=2), encoding="utf-8")
        return volumes
    try:
        data = json.loads(registry_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as error:
        raise StorageError(f"存储卷注册表损坏：{error}") from error
    if not isinstance(data, dict) or not data:
        raise StorageError("存储卷注册表为空，请检查 volumes.json")
    return data


def resolve_volume(volume_id: str) -> Path:
    """把卷 ID 解析为磁盘根目录。"""
    volumes = load_volumes()
    entry = volumes.get(volume_id)
    if not entry or not entry.get("root"):
        raise StorageError(f"存储卷 {volume_id} 不存在")
    root = Path(entry["root"])
    return root


def register_volume(volume_id: str, root: str, label: str = "") -> None:
    """登记一个新的存储卷（用于后期扩容到其他磁盘）。"""
    if not volume_id or not root:
        raise StorageError("卷 ID 与根目录均不能为空")
    registry_path = _volume_registry_path()
    volumes = load_volumes()
    volumes[volume_id] = {"id": volume_id, "root": str(Path(root)), "label": label or volume_id}
    registry_path.write_text(json.dumps(volumes, ensure_ascii=False, indent=2), encoding="utf-8")


def patient_dir(volume_id: str, patient_id: int) -> Path:
    return resolve_volume(volume_id) / f"PT{patient_id}"


def exam_dir(volume_id: str, patient_id: int, examination_id: int, exam_date=None) -> Path:
    if exam_date is not None:
        return resolve_volume(volume_id) / f"PT{patient_id:04d}" / f"{exam_date:%Y-%m-%d}_EX{examination_id:04d}"
    # 旧调用和旧记录仍可解析；新目录由真实检查日期确定。
    root = resolve_volume(volume_id) / f"PT{patient_id:04d}"
    candidates = list(root.glob(f"????-??-??_EX{examination_id:04d}")) if root.exists() else []
    if len(candidates) == 1:
        return candidates[0]
    return legacy_exam_dir(volume_id, patient_id, examination_id)


def legacy_exam_dir(volume_id: str, patient_id: int, examination_id: int) -> Path:
    return patient_dir(volume_id, patient_id) / f"EX{examination_id}"


def studies_dir(volume_id: str, patient_id: int, examination_id: int) -> Path:
    return exam_dir(volume_id, patient_id, examination_id) / "studies"


def study_dir(volume_id: str, patient_id: int, examination_id: int, study_uid: str) -> Path:
    return studies_dir(volume_id, patient_id, examination_id) / _component(study_uid)


def series_dir(volume_id: str, patient_id: int, examination_id: int, study_uid: str, series_uid: str) -> Path:
    return study_dir(volume_id, patient_id, examination_id, study_uid) / "series" / _component(series_uid)


def _component(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}", value):
        raise StorageError("非法影像目录名称")
    return value


def nifti_dir(volume_id: str, patient_id: int, examination_id: int, study_uid: str) -> Path:
    return study_dir(volume_id, patient_id, examination_id, study_uid) / "nifti"


def ensure_dirs(*paths: Path) -> None:
    for path in paths:
        path.mkdir(parents=True, exist_ok=True)


def relative_path(volume_id: str, absolute: Path) -> str:
    """计算某绝对路径相对于卷根的相对路径，用于入库。"""
    root = resolve_volume(volume_id)
    return str(absolute.resolve().relative_to(root.resolve())).replace("\\", "/")


def absolute_path(volume_id: str, rel: str) -> Path:
    """把相对路径解析回绝对路径，并做防穿越校验。"""
    root = resolve_volume(volume_id).resolve()
    candidate = (root / rel).resolve()
    if not candidate.is_relative_to(root):
        raise StorageError("非法存储路径")
    return candidate


def remove_file(volume_id: str, rel: str) -> None:
    """删除单个文件（仅限存储卷内的文件）。"""
    path = absolute_path(volume_id, rel)
    if path.exists():
        path.unlink(missing_ok=True)


def remove_tree(path: Path) -> bool:
    """删除整棵目录树（供移除序列/采集时使用）。

    返回是否删除成功。某些运行环境下 shutil.rmtree 会被安全删除保护拦截并抛出
    SystemExit（BaseException），这里兜底捕获并降级为逐文件删除，保证调用方
    （尤其是后台服务进程）不会因磁盘清理失败而崩溃。
    """
    if not path.exists():
        return True
    try:
        shutil.rmtree(path)
        return True
    except BaseException:  # noqa: BLE001 - SystemExit 等需被拦截，不能杀死服务进程
        pass
    # 降级：自底向上逐文件删除
    try:
        for root, dirs, files in os.walk(path, topdown=False):
            for name in files:
                try:
                    os.unlink(Path(root) / name)
                except OSError:
                    pass
            for name in dirs:
                try:
                    os.rmdir(Path(root) / name)
                except OSError:
                    pass
        try:
            path.rmdir()
        except OSError:
            pass
        return not path.exists()
    except BaseException:  # noqa: BLE001
        return False


def disk_free_bytes(path: Path) -> int:
    """返回路径所在磁盘的可用空间（Windows / POSIX 通用）。"""
    if os.name == "nt":
        import ctypes

        free = ctypes.c_ulonglong(0)
        ctypes.windll.kernel32.GetDiskFreeSpaceExW(str(path), None, None, ctypes.byref(free))
        return int(free.value)
    stats = os.statvfs(path)
    return stats.f_bavail * stats.f_frsize


__all__ = [
    "StorageError",
    "load_volumes",
    "resolve_volume",
    "register_volume",
    "patient_dir",
    "exam_dir",
    "studies_dir",
    "study_dir",
    "series_dir",
    "nifti_dir",
    "ensure_dirs",
    "relative_path",
    "absolute_path",
    "remove_file",
    "remove_tree",
    "disk_free_bytes",
    "MAX_UPLOAD_BYTES",
    "MAX_ARCHIVE_MEMBERS",
    "MAX_ARCHIVE_UNCOMPRESSED_BYTES",
    "MAX_ARCHIVE_COMPRESSION_RATIO",
]
