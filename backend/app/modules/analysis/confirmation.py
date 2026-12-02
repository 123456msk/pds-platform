"""Reuse a successful geometric validation only for byte-identical artifacts."""
from fastapi import HTTPException
from app.core import storage
from .artifacts import cached_sha256
from .contracts import ZONES


def validate_for_confirmation(job):
    result = job.result or {}
    phase = result.get('phase')
    if phase not in {'segmentation', 'alignment'}:
        return
    if not job.output_path:
        raise HTTPException(409, '结果文件缺失，请重新执行分析')
    sources = [result.get('segmentation')] if phase == 'segmentation' else result.get('alignment', [])
    if phase == 'segmentation' and 'ct_segmentation' in result:
        if not (result.get('mri_localization') and result.get('ct_localization')):
            raise HTTPException(409, '请先核对 MRI 全腺掩膜和 CT 分割参考掩膜，确保两边都能计算质心')
        sources.append(result['ct_segmentation'])
    artifacts = {entry['path']: entry['sha256'] for entry in result.get('artifacts', [])}
    root = storage.absolute_path(job.volume_id, job.output_path)
    reusable = bool(sources)
    for source in sources:
        ct_reference = phase == 'segmentation' and (source or {}).get('kind') == 'ct'
        zones = {'wg'} if ct_reference else set(ZONES)
        validation = (source or {}).get('validation', {})
        counts = validation.get('voxel_counts', {})
        if (not validation.get('grid') or validation.get('topology_valid') is False
                or set(counts) != zones or (ct_reference and counts['wg'] <= 0)):
            reusable = False
            break
        masks = source.get('masks') or {}
        paths = [source.get('image'), *masks.values()]
        if set(masks) != zones or any(not path or path not in artifacts for path in paths):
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
