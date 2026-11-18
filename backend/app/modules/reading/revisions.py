"""Create a new stage result for every mask edit, preserving the analysis lineage."""
from copy import deepcopy
from pathlib import Path
from collections import OrderedDict
import hashlib
import os
import secrets
import shutil

import nibabel as nib
import numpy as np
from fastapi import HTTPException
from sqlalchemy import func, select

from app.core import storage
from app.core.security import audit
from app.models import AnalysisJob, ImportJob, now
from app.modules.analysis import service
from app.modules.analysis.artifacts import sha256, write_json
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


_verified_files = OrderedDict()
MASK_VALIDATION_VERSION = 1


def _file_key(path):
    info = path.stat()
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _remember_hash(key, digest):
    _verified_files[key] = digest
    while len(_verified_files) > 512:
        _verified_files.popitem(last=False)


def _verified_hash(path, key):
    cached = _verified_files.get(key)
    if cached is not None:
        return cached
    digest = sha256(path)
    if key != _file_key(path):
        raise HTTPException(409, '原结果文件在保存期间已变化，请重新打开阅片工作台')
    _remember_hash(key, digest)
    return digest


def _copy_artifacts(job, destination: Path, mutable_paths):
    artifacts = (job.result or {}).get('artifacts') or []
    if not artifacts:
        raise HTTPException(409, '分析产物清单缺失，请重新分析')
    registered = {}
    for item in artifacts:
        relative = item.get('path')
        source = artifact_path(job, relative)
        target = _inside(destination, relative)
        if relative in registered or relative == 'manifest.json':
            raise HTTPException(409, '分析产物清单存在重复或非法条目')
        source_key = _file_key(source)
        if not item.get('sha256') or _verified_hash(source, source_key) != item['sha256']:
            raise HTTPException(409, '原结果文件已变化，请重新打开阅片工作台')
        registered[relative] = deepcopy(item)
        target.parent.mkdir(parents=True, exist_ok=True)
        linked = False
        if relative in mutable_paths:
            shutil.copy2(source, target)
        else:
            # Completed job artifacts are immutable. A changed mask always gets its own inode.
            try:
                os.link(source, target)
                linked = True
            except OSError:
                shutil.copy2(source, target)
        # A hard link can update ctime. Check that the version/identity still
        # matches the verified file before caching either path under a new key.
        current_key, target_key = _file_key(source), _file_key(target)
        if ((linked and (source_key[:4] != current_key[:4] or target_key != current_key))
                or (not linked and source_key != current_key)):
            raise HTTPException(409, '原结果文件在保存期间已变化，请重新打开阅片工作台')
        _remember_hash(current_key, item['sha256'])
        _remember_hash(target_key, item['sha256'])
    return registered


def _revision_artifacts(root, registered, changed_paths):
    result = []
    for path in sorted(root.rglob('*')):
        if not path.is_file() or any(part.startswith('.') for part in path.relative_to(root).parts):
            continue
        relative = path.relative_to(root).as_posix()
        if relative == 'manifest.json':
            continue
        if relative in registered and relative not in changed_paths:
            result.append(registered[relative])
        else:
            result.append({'id': hashlib.sha256(relative.encode()).hexdigest()[:20], 'path': relative,
                'filename': path.name, 'size_bytes': path.stat().st_size, 'sha256': sha256(path)})
    return result


def _load_masks(root: Path, item: dict) -> tuple[dict, dict]:
    image = nib.load(str(_inside(root, item['image'])), mmap=False)
    if image.ndim not in (3, 4):
        raise HTTPException(422, '标注需要三维空间影像')
    shape = image.shape[:3]
    if not np.isfinite(image.affine).all() or abs(np.linalg.det(image.affine[:3, :3])) < 1e-12:
        raise HTTPException(422, '影像空间坐标无效')
    if set(item.get('masks', {})) != set(ZONES):
        raise HTTPException(409, '结果必须包含完整前列腺、外周带和移行带三个 mask')
    images, arrays = {}, {}
    for zone in ZONES:
        mask = nib.load(str(_inside(root, item['masks'][zone])), mmap=False)
        if mask.ndim != 3 or mask.shape != shape or not np.allclose(mask.affine, image.affine, atol=1e-4, rtol=0):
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


def _validate_masks(root: Path, item: dict, *, strict=True, loaded=None) -> dict:
    images, arrays = loaded if loaded is not None else _load_masks(root, item)
    counts = {zone: int(np.count_nonzero(array)) for zone, array in arrays.items()}
    issues = []
    if any(count == 0 for count in counts.values()):
        issues.append('完整前列腺、外周带和移行带均需保留非空标注')
    if np.any((arrays['pz'] | arrays['tz']) > arrays['wg']):
        issues.append('分区不能超出完整前列腺范围')
    if strict and issues:
        raise HTTPException(422, f"{item.get('kind', '').upper()}：{'；'.join(issues)}")
    reference = images['wg']
    # NIfTI RAS -> the LPS grid used by existing result validators and viewers.
    affine = np.diag([-1., -1., 1., 1.]) @ reference.affine
    spacing = np.linalg.norm(affine[:3, :3], axis=0)
    return {'mask_validation_version': MASK_VALIDATION_VERSION,
        'voxel_counts': counts, 'topology_valid': not issues, 'issues': issues,
        'grid': {'size': list(reference.shape), 'spacing': spacing.tolist(),
        'origin_lps': affine[:3, 3].tolist(), 'direction_lps': (affine[:3, :3] / spacing).ravel().tolist()}}


def validate_revision_for_confirmation(job):
    """Drafts can contain partial edits; only valid final masks may be confirmed."""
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
            _validate_masks(root, source, strict=True)
    except (OSError, ValueError, nib.filebasedimages.ImageFileError, storage.StorageError):
        raise HTTPException(422, '结果文件不可读取或空间信息无效，请重新打开检查') from None


def _write_mask(target, original, array):
    header = original.header.copy()
    header.set_data_dtype(np.uint8)
    header.set_slope_inter(1, 0)
    nib.save(original.__class__(array, original.affine, header=header), str(target))


def _apply_changes(root: Path, source: dict, changes):
    images, arrays = _load_masks(root, source)
    labels = np.zeros(images['wg'].shape, dtype=np.uint8, order='F')
    labels[arrays['wg'] > 0] = 1
    labels[arrays['pz'] > 0] = 2
    labels[arrays['tz'] > 0] = 3
    flat = labels.ravel(order='F')  # NIfTI x-fast order, independent of display orientation.
    indices = np.fromiter((change.index for change in changes), dtype=np.int64, count=len(changes))
    values = np.fromiter((change.label for change in changes), dtype=np.uint8, count=len(changes))
    if np.any(indices >= flat.size):
        raise HTTPException(422, '标注差异索引超出三维体积范围')
    if len(np.unique(indices)) != len(indices):
        raise HTTPException(422, '同一体素不能在一次保存中出现重复差异')
    count = int(np.count_nonzero(flat[indices] != values))
    if not count:
        raise HTTPException(422, '没有需要保存的标注变化')
    flat[indices] = values
    arrays = {'wg': (labels > 0).astype(np.uint8), 'pz': (labels == 2).astype(np.uint8), 'tz': (labels == 3).astype(np.uint8)}
    for zone, array in arrays.items():
        _write_mask(_inside(root, source['masks'][zone]), images[zone], array)
    return count, (images, arrays)


def _apply_mask_patch(root: Path, source: dict, masks):
    images, arrays = _load_masks(root, source)
    changed = 0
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
            _write_mask(_inside(root, source['masks'][zone]), images[zone], updated)
            arrays[zone] = updated
            changed += count
    if not changed:
        raise HTTPException(422, '没有需要保存的标注变化')
    return changed, (images, arrays)


def _remove_created(path: Path | None, allowed_parent: Path | None):
    if path is None or allowed_parent is None:
        return
    resolved, parent = path.resolve(), allowed_parent.resolve()
    if resolved != parent and resolved.is_relative_to(parent) and resolved.is_dir():
        shutil.rmtree(resolved)


def _replace_masks(root: Path, source: dict, paths: dict) -> int:
    changed, images, arrays = 0, {}, {}
    for zone in ZONES:
        target = _inside(root, source['masks'][zone])
        original, replacement = nib.load(str(target), mmap=False), nib.load(str(paths[zone]), mmap=False)
        if replacement.ndim != 3 or replacement.shape != original.shape or not np.allclose(replacement.affine, original.affine, atol=1e-4, rtol=0):
            raise HTTPException(422, f'{zone.upper()} 标注与原影像的尺寸或空间坐标不一致')
        if replacement.get_data_dtype() != np.dtype('uint8'):
            raise HTTPException(422, f'{zone.upper()} 标注必须使用 8 位二值格式')
        # Decode each gzip once; repeated proxy slicing would repeatedly decompress a large volume.
        original_array = np.asanyarray(original.dataobj)
        replacement_array = _binary_mask(replacement, zone)
        for index in range(original.shape[2]):
            incoming = replacement_array[:, :, index]
            changed += int(np.count_nonzero(incoming != original_array[:, :, index]))
        _write_mask(target, original, replacement_array)
        images[zone], arrays[zone] = replacement, replacement_array
        del original_array, incoming
    if not changed:
        raise HTTPException(422, '没有需要保存的标注变化')
    return changed, (images, arrays)


def save_revision(db, request, user, examination_id, payload, replacement_paths=None, *, mask_changes=None):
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
    if result.get('phase') != phase:
        raise HTTPException(409, '分析阶段信息不一致')
    source = next((value for value in job_sources(original) if value.get('kind') == payload.kind), None)
    if source is None:
        raise HTTPException(404, '该分析结果中没有所选模态')
    from app.modules.imaging.spatial import describe_path
    image_path = artifact_path(original, source['image'])
    grid_id = describe_path(image_path)['grid_id']
    content_id = next((entry.get('sha256') for entry in result.get('artifacts', [])
                       if entry.get('path') == source['image']), None)
    if (payload.base_grid_id != grid_id or not content_id
            or payload.base_image_content_id != content_id):
        raise HTTPException(409, '影像空间或文件版本已更新，请重新打开结果后修改标注')

    job_no = f'EDIT-{now():%Y%m%d}-{secrets.token_hex(5).upper()}'
    parent = storage.exam_dir(original.volume_id, exam.patient_id, exam.id, exam.exam_date) / 'analysis' / job_no
    # The per-job parent is already created exclusively; a short staging name
    # allows the same deep Windows paths as the published revision.
    pending = parent / '.pending'
    destination = parent / 'revision-1'
    published = committed = False
    try:
        # Resolve the final location against the configured volume before creating anything.
        storage.relative_path(original.volume_id, destination)
        parent.mkdir(parents=True, exist_ok=False)
        pending.mkdir()
        mask_paths = source.get('masks') or {}
        if set(mask_paths) != set(ZONES) or len(set(mask_paths.values())) != len(ZONES):
            raise HTTPException(409, '结果必须包含完整前列腺、外周带和移行带三个独立 mask')
        mutable_paths = {mask_paths[zone] for zone in (mask_changes or mask_paths)}
        registered = _copy_artifacts(original, pending, mutable_paths)
        all_sources = list(result.get('alignment') or []) if phase == 'alignment' else [result['segmentation']]
        edited = next(value for value in all_sources if value.get('kind') == payload.kind)
        changed_paths = {_inside(pending, path) for path in mutable_paths}
        # A replacement provider may reuse the segmentation files in its alignment
        # output. Keep every reference to the edited files consistent in the new manifest.
        references = [result.get('segmentation'), *(result.get('alignment') or [])]
        affected = [item for item in references if item and changed_paths.intersection(
            _inside(pending, path) for path in item.get('masks', {}).values())]
        for item in affected:
            if not any(item is existing for existing in all_sources):
                all_sources.append(item)
        for item in all_sources:
            if item.get('image') not in registered or any(path not in registered for path in item.get('masks', {}).values()):
                raise HTTPException(409, '影像或标注不在原结果产物清单中')
        if replacement_paths is not None:
            changed_count, loaded = _replace_masks(pending, edited, replacement_paths)
        elif mask_changes is not None:
            changed_count, loaded = _apply_mask_patch(pending, edited, mask_changes)
        else:
            changed_count, loaded = _apply_changes(pending, edited, payload.changes)
        affected_ids = {id(item) for item in affected}
        for item in all_sources:
            # All copied files have already matched their manifest digests. Only
            # unchanged sources with a prior validation from this code can reuse it.
            validation = item.get('validation') or {}
            if (item is not edited and id(item) not in affected_ids
                    and _inside(pending, item['image']) not in changed_paths
                    and validation.get('mask_validation_version') == MASK_VALIDATION_VERSION):
                continue
            item['validation'] = _validate_masks(pending, item, strict=False, loaded=loaded if item is edited else None)
        del loaded
        timestamp = now()
        revision = {'edited_from_job_id': original.id, 'source_id': payload.base_source_id,
            'kind': payload.kind, 'changed_voxels': changed_count, 'edited_by': user.id,
            'edited_at': timestamp.isoformat(), 'index_order': 'nifti_x_fast'}
        if mask_changes is not None:
            revision.update(edit_format='binary_mask_patch', mask_zones=sorted(mask_changes))
        else:
            revision['labels'] = {'0': 'background', '1': 'wg_only', '2': 'pz', '3': 'tz'}
        result['analysis_run_id'] = result.get('analysis_run_id') or original.id
        result.update(review_status='pending', edited_from_job_id=original.id, edited_by=user.id,
            edited_at=timestamp.isoformat(), edits=[*(result.get('edits') or []), revision])
        result.pop('confirmed_by', None); result.pop('confirmed_at', None)
        for item in affected:
            item['metadata'] = {**item.get('metadata', {}), 'manual_revision': revision}
        write_json(pending / 'edits' / f'{job_no}.json', revision)
        result['artifacts'] = _revision_artifacts(pending, registered, mutable_paths)
        for artifact in result['artifacts']:
            _remember_hash(_file_key(_inside(pending, artifact['path'])), artifact['sha256'])
        write_json(pending / 'manifest.json', result)
        pending.rename(destination)
        published = True
        job = AnalysisJob(job_no=job_no, patient_id=original.patient_id, examination_id=exam.id,
            model_version_id=original.model_version_id, modality=original.modality, status='succeeded', progress=100,
            stage='人工标注已保存，待确认', attempts=1, created_by=user.id, started_at=timestamp, finished_at=timestamp,
            input_snapshot=deepcopy(original.input_snapshot), provider_snapshot=deepcopy(original.provider_snapshot),
            result=result, volume_id=original.volume_id, output_path=storage.relative_path(original.volume_id, destination))
        db.add(job); db.flush()
        audit(db, request, user, '修订影像标注', job.job_no,
            f'来源 {original.job_no} / {payload.kind} / {changed_count} 个体素；后续阶段需重新执行')
        from app.modules.analysis.workflow import state
        workflow = state(db, exam)
        can_confirm = not workflow['problems'] and all(not item['validation']['issues'] for item in all_sources)
        db.commit()
        committed = True
        return {'job_id': job.id, 'source_id': f'job-{job.id}-{payload.kind}',
            'review_status': 'pending', 'is_current': True, 'can_confirm': can_confirm, 'workflow': workflow,
            'validation_issues': [{'kind': item.get('kind'), 'issues': item['validation']['issues']}
                for item in all_sources if item['validation']['issues']]}
    except HTTPException:
        db.rollback()
        raise
    except (OSError, ValueError, nib.filebasedimages.ImageFileError) as error:
        db.rollback()
        raise HTTPException(422, '标注结果无法保存，请检查影像与标注文件') from error
    except Exception:
        db.rollback()
        raise
    finally:
        if not committed:
            _remove_created(destination if published else pending, parent)
            if parent.exists() and not any(parent.iterdir()):
                parent.rmdir()
