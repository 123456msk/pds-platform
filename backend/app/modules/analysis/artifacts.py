"""Readable, immutable per-job artifacts and atomic manifests."""
import hashlib
import json
from pathlib import Path
from uuid import uuid4


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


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
    temporary = path.with_name(f'.{path.name}.{uuid4().hex}.tmp')
    try:
        temporary.write_text(json.dumps(relative_values(value, root) if root else value, ensure_ascii=False,
            indent=2, allow_nan=False), encoding='utf-8')
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def artifact_index(root: Path) -> list[dict]:
    result = []
    for path in sorted(root.rglob('*')):
        if not path.is_file() or any(part.startswith('.') for part in path.relative_to(root).parts):
            continue
        relative = path.relative_to(root).as_posix()
        if relative == 'manifest.json':
            continue
        result.append({'id': hashlib.sha256(relative.encode()).hexdigest()[:20], 'path': relative,
            'filename': path.name, 'size_bytes': path.stat().st_size, 'sha256': sha256(path)})
    return result
