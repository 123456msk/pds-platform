"""Readable, immutable per-job artifacts and atomic manifests."""
import hashlib
import json
import os
import shutil
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

FileVersion = tuple[int, int, int, int]
VerifiedArtifacts = dict[Path, tuple[FileVersion, str]]
ReusableArtifacts = dict[str, tuple[Path, FileVersion, FileVersion]]


def link_nifti(source: Path, target: Path) -> bool:
    """Share immutable image bytes when the filesystem supports hard links."""
    if not source.name.lower().endswith(('.nii', '.nii.gz')):
        return False
    try:
        os.link(source, target)
        return True
    except OSError:
        if target.exists():
            raise
        # Separate volumes and filesystems without hard links still support copies.
        return False


def reuse_artifact(source, target):
    source, target = Path(source), Path(target)
    if not link_nifti(source, target):
        shutil.copy2(source, target)
    return str(target)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def file_version(path: Path) -> FileVersion:
    info = path.stat()
    return (info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino)


@lru_cache(maxsize=256)
def _cached_sha256(path: str, version):
    value = sha256(Path(path))
    if file_version(Path(path)) != version:
        raise ValueError('文件在校验期间发生变化')
    return value


def cached_sha256(path: Path):
    """Hash once per observed file version in this process."""
    path = path.resolve()
    return _cached_sha256(str(path), file_version(path))


def copy_with_digest(source: Path, target: Path, expected: str, checkpoint) -> tuple[FileVersion, str]:
    """Share immutable NIfTI inputs, falling back to a single verified copy."""
    version = file_version(source)
    if link_nifti(source, target):
        try:
            # Creating a hard link can update ctime without changing file content.
            linked_version = file_version(source)
            if version[:2] + version[3:] != linked_version[:2] + linked_version[3:]:
                raise ValueError('文件在准备期间发生变化')
            checkpoint()
            checksum = cached_sha256(source)
            if checksum != expected or file_version(source) != linked_version or file_version(target) != linked_version:
                raise ValueError('文件内容与已记录的摘要不一致')
            return linked_version, checksum
        except BaseException:
            target.unlink(missing_ok=True)
            raise
    digest = hashlib.sha256()
    with source.open('rb') as incoming, target.open('xb') as outgoing:
        try:
            for block in iter(lambda: incoming.read(4 * 1024 * 1024), b''):
                digest.update(block)
                outgoing.write(block)
                checkpoint()
        except BaseException:
            outgoing.close()
            target.unlink(missing_ok=True)
            raise
    checksum = digest.hexdigest()
    if checksum != expected or file_version(source) != version:
        target.unlink(missing_ok=True)
        raise ValueError('文件内容与已记录的摘要不一致')
    return file_version(target), checksum


def current_cached_digest(path: Path, verified: VerifiedArtifacts) -> str | None:
    record = verified.get(path.resolve())
    if record and file_version(path) == record[0]:
        return record[1]
    return None


def relative_values(value, root: Path):
    if isinstance(value, Path):
        return value.relative_to(root).as_posix() if value.is_relative_to(root) else str(value)
    if isinstance(value, str) and value.startswith(str(root) + '/') or isinstance(value, str) and value.startswith(str(root) + '\\'):
        return Path(value).relative_to(root).as_posix()
    if isinstance(value, dict):
        return {key: relative_values(item, root) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [relative_values(item, root) for item in value]
    return value


def write_json(path: Path, value, root: Path | None = None):
    path.parent.mkdir(parents=True, exist_ok=True)
    # Keep the atomic sibling name short enough for deep Windows imaging volumes.
    temporary = path.with_name(f'.{uuid4().hex[:16]}.tmp')
    try:
        temporary.write_text(json.dumps(relative_values(value, root) if root else value, ensure_ascii=False,
            indent=2, allow_nan=False), encoding='utf-8')
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def artifact_index(root: Path, verified: VerifiedArtifacts | None = None) -> list[dict]:
    result = []
    for path in sorted(root.rglob('*')):
        if not path.is_file() or any(part.startswith('.') for part in path.relative_to(root).parts):
            continue
        relative = path.relative_to(root).as_posix()
        if relative == 'manifest.json':
            continue
        digest = current_cached_digest(path, verified) if verified else None
        result.append({'id': hashlib.sha256(relative.encode()).hexdigest()[:20], 'path': relative,
            'filename': path.name, 'size_bytes': path.stat().st_size, 'sha256': digest or sha256(path)})
    return result
