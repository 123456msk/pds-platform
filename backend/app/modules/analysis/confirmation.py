"""Reuse a successful geometric validation only for byte-identical artifacts."""
from fastapi import HTTPException
from app.core import storage
from .artifacts import cached_sha256


def validate_for_confirmation(job):
    result = job.result or {}
    phase = result.get('phase')
    if phase not in {'segmentation', 'alignment'}:
        return
    if not job.output_path:
        raise HTTPException(409, '结果文件缺失，请重新执行分析')
    sources = [result.get('segmentation')] if phase == 'segmentation' else result.get('alignment', [])
    artifacts = {entry['path']: entry['sha256'] for entry in result.get('artifacts', [])}
    root = storage.absolute_path(job.volume_id, job.output_path)
    reusable = bool(sources)
    for source in sources:
        validation = (source or {}).get('validation', {})
        counts = validation.get('voxel_counts', {})
        if not validation.get('grid') or validation.get('topology_valid') is False or any(
                counts.get(zone, 0) <= 0 for zone in ('wg', 'pz', 'tz')):
            reusable = False
            break
        paths = [source.get('image'), *(source.get('masks') or {}).values()]
        if len(paths) != 4 or any(not path or path not in artifacts for path in paths):
            reusable = False
            break
        for relative in paths:
            path = (root / relative).resolve()
            if not path.is_relative_to(root.resolve()) or not path.is_file():
                raise HTTPException(409, '结果文件缺失，请重新执行分析')
            try:
                checksum = cached_sha256(path)
            except (OSError, ValueError):
                raise HTTPException(409, '结果文件在校验期间发生变化，请重新打开结果') from None
            if checksum != artifacts[relative]:
                raise HTTPException(409, '结果文件已变化，请重新保存或执行分析')
    if not reusable:
        from app.modules.reading.revisions import validate_revision_for_confirmation
        validate_revision_for_confirmation(job)
