"""Publish changed mask files together by switching the job’s artifact references."""
from copy import deepcopy
from pathlib import Path
import hashlib
import secrets
from tempfile import TemporaryDirectory

import nibabel as nib
import numpy as np
from fastapi import HTTPException
from sqlalchemy import func, select

from app.core import storage
from app.core.security import audit
from app.models import AnalysisJob, ImportJob, now
from app.modules.analysis import service
from app.modules.analysis.artifacts import cached_sha256, sha256
from app.modules.analysis.contracts import ZONES
from app.modules.analysis.workflow import current_jobs
from .api import artifact_path, exam_record, job_sources


def _inside(root: Path, relative: str) -> Path:
    if not isinstance(relative, str) or not relative:
        raise HTTPException(409, '分析产物清单不完整，请重新分析')
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()) or path == root.resolve():
        raise HTTPException(409, '分析产物路径无效')
    return path


MASK_VALIDATION_VERSION = 2


def _reference_image(root: Path, item: dict):
    image = nib.load(str(_inside(root, item['image'])), mmap=False)
    if image.ndim not in (3, 4) or not all(image.shape[:3]):
        raise HTTPException(422, '标注需要三维空间影像')
    if not np.isfinite(image.affine).all() or abs(np.linalg.det(image.affine[:3, :3])) < 1e-12:
        raise HTTPException(422, '影像空间坐标无效')
    if set(item.get('masks', {})) != set(ZONES):
        raise HTTPException(409, '结果必须包含完整前列腺、外周带和移行带三个 mask')
    return image


def _matches_grid(mask, image):
    return (mask.ndim == 3 and mask.shape == image.shape[:3]
            and np.allclose(mask.affine, image.affine, atol=1e-4, rtol=0))


def _load_masks(root: Path, item: dict) -> tuple[dict, dict]:
    image = _reference_image(root, item)
    images, arrays = {}, {}
    for zone in ZONES:
        mask = nib.load(str(_inside(root, item['masks'][zone])), mmap=False)
        if not _matches_grid(mask, image):
            raise HTTPException(422, f'{zone.upper()} 标注与影像的尺寸或空间坐标不一致')
        images[zone] = mask
        arrays[zone] = _binary_mask(mask, zone)
    return images, arrays


def _binary_mask(image, zone):
    array = np.asanyarray(image.dataobj)
    if array.dtype == np.uint8:
        valid = array.max(initial=0) <= 1
    else:
        valid = np.logical_or(array == 0, array == 1).all()
    if not valid:
        raise HTTPException(422, f'{zone.upper()} 必须为二值标注')
    return array.astype(np.uint8, copy=False)


def _validate_masks(root: Path, item: dict, *, loaded=None) -> dict:
    images, arrays = loaded if loaded is not None else _load_masks(root, item)
    counts = {zone: int(np.count_nonzero(array)) for zone, array in arrays.items()}
    reference = images['wg']
    # NIfTI RAS -> the LPS grid used by existing result validators and viewers.
    affine = np.diag([-1., -1., 1., 1.]) @ reference.affine
    spacing = np.linalg.norm(affine[:3, :3], axis=0)
    return {'mask_validation_version': MASK_VALIDATION_VERSION,
        'voxel_counts': counts, 'issues': [],
        'grid': {'size': list(reference.shape), 'spacing': spacing.tolist(),
        'origin_lps': affine[:3, 3].tolist(), 'direction_lps': (affine[:3, :3] / spacing).ravel().tolist()}}


def validate_revision_for_confirmation(job):
    """Confirm that the saved binary layers match their reference image grid."""
    if (job.result or {}).get('phase') not in {'segmentation', 'alignment'}:
        return
    if not job.output_path:
        raise HTTPException(409, '结果文件缺失，请重新执行分析')
    try:
        root = storage.absolute_path(job.volume_id, job.output_path)
        sources = job_sources(job)
        if not sources:
            raise HTTPException(409, '结果影像清单缺失')
        for source in sources:
            _validate_masks(root, source)
    except (OSError, ValueError, nib.filebasedimages.ImageFileError, storage.StorageError):
        raise HTTPException(422, '结果文件不可读取或空间信息无效，请重新打开检查') from None


def _write_mask(target, original, array):
    header = original.header.copy()
    header.set_data_dtype(np.uint8)
    header.set_slope_inter(1, 0)
    nib.save(original.__class__(array, original.affine, header=header), str(target))


def _apply_changes(root: Path, source: dict, changes):
    images, arrays = _load_masks(root, source)
    indices = np.fromiter((change.index for change in changes), dtype=np.int64, count=len(changes))
    values = np.fromiter((change.label for change in changes), dtype=np.uint8, count=len(changes))
    if np.any(indices >= arrays['wg'].size):
        raise HTTPException(422, '标注差异索引超出三维体积范围')
    if len(np.unique(indices)) != len(indices):
        raise HTTPException(422, '同一体素不能在一次保存中出现重复差异')
    # Legacy clients send a single merged label per voxel. Decode that label
    # only where edited so other voxels retain their independent mask values.
    originals = {zone: arrays[zone].ravel(order='F')[indices] for zone in ZONES}
    previous = originals['wg'].copy()
    previous[originals['pz'] != 0] = 2
    previous[originals['tz'] != 0] = 3
    dirty = previous != values
    count = int(np.count_nonzero(dirty))
    if not count:
        raise HTTPException(422, '没有需要保存的标注变化')
    updated_zones = set()
    for zone, labels in {'wg': values > 0, 'pz': values == 2, 'tz': values == 3}.items():
        changed = dirty & (originals[zone] != labels)
        if changed.any():
            updated = arrays[zone].copy(order='F')
            updated.ravel(order='F')[indices[changed]] = labels[changed]
            arrays[zone] = updated
            updated_zones.add(zone)
    return count, images, arrays, updated_zones


def _apply_mask_patch(root: Path, source: dict, masks):
    images, arrays = _load_masks(root, source)
    changed, updated_zones = 0, set()
    for zone, changes in masks.items():
        updated = arrays[zone].copy(order='F')
        flat = updated.ravel(order='F')
        indices = np.fromiter((change.index for change in changes), dtype=np.int64, count=len(changes))
        values = np.fromiter((change.label for change in changes), dtype=np.uint8, count=len(changes))
        if np.any(indices >= flat.size) or len(np.unique(indices)) != len(indices):
            raise HTTPException(422, '同一掩膜的标注差异索引存在重复或超出三维体积范围')
        count = int(np.count_nonzero(flat[indices] != values))
        if count:
            flat[indices] = values
            arrays[zone] = updated
            updated_zones.add(zone)
            changed += count
    if not changed:
        raise HTTPException(422, '没有需要保存的标注变化')
    return changed, images, arrays, updated_zones


def _replace_masks(root: Path, source: dict, paths: dict):
    image = _reference_image(root, source)
    changed, images, arrays, updated_zones = 0, {}, {}, set()
    for zone in ZONES:
        target = _inside(root, source['masks'][zone])
        original, replacement = nib.load(str(target), mmap=False), nib.load(str(paths[zone]), mmap=False)
        if not _matches_grid(original, image) or not _matches_grid(replacement, image):
            raise HTTPException(422, f'{zone.upper()} 标注与原影像的尺寸或空间坐标不一致')
        if replacement.get_data_dtype() != np.dtype('uint8'):
            raise HTTPException(422, f'{zone.upper()} 标注必须使用 8 位二值格式')
        # Decode each gzip once; repeated proxy slicing would repeatedly decompress a large volume.
        original_array = np.asanyarray(original.dataobj)
        replacement_array = _binary_mask(replacement, zone)
        count = sum(int(np.count_nonzero(replacement_array[:, :, index] != original_array[:, :, index]))
                    for index in range(original.shape[2]))
        if count:
            changed += count
            updated_zones.add(zone)
        images[zone], arrays[zone] = original, replacement_array
        del original_array
    if not changed:
        raise HTTPException(422, '没有需要保存的标注变化')
    return changed, images, arrays, updated_zones


def save_revision(db, request, user, examination_id, payload, replacement_paths=None, *, mask_changes=None):
    """Keep the same job and write only the masks whose voxels changed."""
    exam = exam_record(db, examination_id, lock=True)
    if (exam.workflow or {}).get('archived_report_id'):
        raise HTTPException(409, '检查已归档，不能修改标注')
    service.ensure_analysis_idle(db, examination_id)
    imports = db.scalar(select(func.count()).select_from(ImportJob).where(
        ImportJob.examination_id == examination_id, ImportJob.status.in_(['uploading', 'queued', 'parsing'])))
    if imports:
        raise HTTPException(409, '影像正在导入，请等待结束后修改标注')
    chain, _ = current_jobs(db, exam)
    original = db.scalar(select(AnalysisJob).where(AnalysisJob.id == payload.job_id).with_for_update()
        .execution_options(populate_existing=True))
    if original is None or original.examination_id != examination_id:
        raise HTTPException(404, '分析结果不存在或不属于本次检查')
    phase = (original.input_snapshot or {}).get('phase')
    if phase not in {'segmentation', 'alignment'} or original.status != 'succeeded':
        raise HTTPException(409, '仅能修改已完成的分割或对齐结果')
    if phase not in chain or chain[phase].id != original.id:
        raise HTTPException(409, '当前结果已有新版本，请刷新后重新修改')
    if payload.base_source_id != f'job-{original.id}-{payload.kind}':
        raise HTTPException(409, '编辑基线不一致，请重新打开结果')
    result = deepcopy(original.result)
    base_revision = getattr(payload, 'base_mask_revision', None)
    if base_revision is not None and base_revision != (result.get('revision') or {}).get('id', ''):
        raise HTTPException(409, '标注版本已更新，请重新打开阅片工作台')
    if result.get('phase') != phase:
        raise HTTPException(409, '分析阶段信息不一致')
    source = next((value for value in job_sources(original) if value.get('kind') == payload.kind), None)
    if source is None:
        raise HTTPException(404, '该分析结果中没有所选模态')
    from app.modules.imaging.spatial import describe_path
    root = storage.absolute_path(original.volume_id, original.output_path)
    image_path = artifact_path(original, source['image'])
    grid_id = describe_path(image_path)['grid_id']
    content_id = next((entry.get('sha256') for entry in result.get('artifacts', [])
                       if entry.get('path') == source['image']), None)
    if (payload.base_grid_id != grid_id or not content_id
            or payload.base_image_content_id != content_id):
        raise HTTPException(409, '影像空间或文件版本已更新，请重新打开结果后修改标注')

    mask_paths = source.get('masks') or {}
    if set(mask_paths) != set(ZONES) or len(set(mask_paths.values())) != len(ZONES):
        raise HTTPException(409, '结果必须包含完整前列腺、外周带和移行带三个独立 mask')
    all_sources = list(result.get('alignment') or []) if phase == 'alignment' else [result['segmentation']]
    edited = next(value for value in all_sources if value.get('kind') == payload.kind)
    artifacts_by_path = {entry['path']: entry for entry in result.get('artifacts', [])}
    for relative in mask_paths.values():
        entry = artifacts_by_path.get(relative)
        if not entry or cached_sha256(_inside(root, relative)) != entry['sha256']:
            raise HTTPException(409, '原结果文件已变化，请重新打开阅片工作台')
    if replacement_paths is not None:
        changed_count, images, arrays, updated_zones = _replace_masks(root, edited, replacement_paths)
    elif mask_changes is not None:
        changed_count, images, arrays, updated_zones = _apply_mask_patch(root, edited, mask_changes)
    else:
        changed_count, images, arrays, updated_zones = _apply_changes(root, edited, payload.changes)

    revision_id = secrets.token_hex(8)
    timestamp = now()
    revision = {'id': revision_id, 'source_id': payload.base_source_id,
        'kind': payload.kind, 'changed_voxels': changed_count, 'edited_by': user.id,
        'edited_at': timestamp.isoformat(), 'index_order': 'nifti_x_fast'}
    if mask_changes is not None:
        revision.update(edit_format='binary_mask_patch', mask_zones=sorted(updated_zones))
    else:
        revision['labels'] = {'0': '背景', '1': '仅完整前列腺', '2': '外周带', '3': '移行带'}

    # An immutable revision directory lets the database commit switch all
    # references together. Readers and historical jobs keep their old files.
    parent = _inside(root, 'mask-revisions')
    destination = parent / f'{original.id}-{revision_id}'
    parent.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix='.pending-', dir=parent) as temporary:
        work = Path(temporary) / 'masks'
        work.mkdir()
        updated_paths = {}
        for zone in sorted(updated_zones):
            filename = f'{payload.kind}_{zone}_mask.nii.gz'
            path = work / filename
            _write_mask(path, images[zone], arrays[zone])
            saved = nib.load(path)
            if not _matches_grid(saved, images[zone]) or not np.array_equal(_binary_mask(saved, zone), arrays[zone]):
                raise HTTPException(422, f'{zone.upper()} 标注写入校验失败')
            relative = (destination / filename).relative_to(root).as_posix()
            updated_paths[mask_paths[zone]] = relative
            artifacts_by_path[relative] = {'id': hashlib.sha256(relative.encode()).hexdigest()[:20],
                'path': relative, 'filename': filename, 'size_bytes': path.stat().st_size, 'sha256': sha256(path)}

        for item in all_sources:
            affected = bool(updated_paths.keys() & set(item['masks'].values()))
            validation = _validate_masks(root, item, loaded=(images, arrays) if item is edited else None)
            if affected:
                item['masks'] = {zone: updated_paths.get(relative, relative) for zone, relative in item['masks'].items()}
                for zone, relative in item['masks'].items():
                    if item is not edited and relative in updated_paths.values():
                        target = nib.load(work / Path(relative).name)
                        if not _matches_grid(target, _reference_image(root, item)):
                            raise HTTPException(422, '修订标注与引用影像的空间坐标不一致')
                        validation['voxel_counts'][zone] = int(np.count_nonzero(_binary_mask(target, zone)))
                item['metadata'] = {**item.get('metadata', {}), 'manual_revision': revision}
            validation['artifact_sha256'] = {role: artifacts_by_path[relative]['sha256']
                for role, relative in {'image': item['image'], **item['masks']}.items()}
            item['validation'] = validation
        result.update(review_status='pending', edited_by=user.id, edited_at=timestamp.isoformat(),
            edits=[*(result.get('edits') or []), revision], revision=revision, artifacts=list(artifacts_by_path.values()))
        result.pop('confirmed_by', None)
        result.pop('confirmed_at', None)
        original.stage = '人工标注已保存，待确认'
        original.result = result
        audit(db, request, user, '修订影像标注', original.job_no,
            f'{payload.kind} / {changed_count} 个体素；后续阶段需重新执行')
        db.flush()
        work.rename(destination)
        db.commit()
    from app.modules.analysis.workflow import state
    workflow = state(db, exam)
    can_confirm = not workflow['problems'] and all(not item['validation']['issues'] for item in all_sources)
    return {'job_id': original.id, 'source_id': f'job-{original.id}-{payload.kind}',
        'review_status': 'pending', 'mask_revision': revision_id, 'is_current': True, 'can_confirm': can_confirm, 'workflow': workflow,
        'validation_issues': [{'kind': item.get('kind'), 'issues': item['validation']['issues']}
            for item in all_sources if item['validation']['issues']]}
