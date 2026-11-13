"""Create a new stage result for every mask edit, preserving the analysis lineage."""
from copy import deepcopy
from pathlib import Path
import secrets
import shutil
from uuid import uuid4

import nibabel as nib
import numpy as np
from fastapi import HTTPException
from sqlalchemy import func, select

from app.core import storage
from app.core.security import audit
from app.models import AnalysisJob, ImportJob, now
from app.modules.analysis import service
from app.modules.analysis.artifacts import artifact_index, sha256, write_json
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


def _copy_artifacts(job, destination: Path):
    artifacts = (job.result or {}).get('artifacts') or []
    if not artifacts:
        raise HTTPException(409, '分析产物清单缺失，请重新分析')
    registered = set()
    for item in artifacts:
        relative = item.get('path')
        source = artifact_path(job, relative)
        target = _inside(destination, relative)
        if relative in registered or relative == 'manifest.json':
            raise HTTPException(409, '分析产物清单存在重复或非法条目')
        registered.add(relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        if not item.get('sha256') or sha256(target) != item['sha256']:
            raise HTTPException(409, '原结果文件已变化，请重新打开阅片工作台')
    return registered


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
        array = np.asanyarray(mask.dataobj)
        if not np.isin(array, [0, 1]).all():
            raise HTTPException(422, f'{zone.upper()} 必须为二值标注')
        images[zone], arrays[zone] = mask, array
    return images, arrays


def _validate_masks(root: Path, item: dict, *, strict=True) -> dict:
    images, arrays = _load_masks(root, item)
    counts = {zone: int(np.count_nonzero(array)) for zone, array in arrays.items()}
    issues = []
    if any(count == 0 for count in counts.values()):
        issues.append('完整前列腺、外周带和移行带均需保留非空标注')
    if np.any((arrays['pz'] > 0) & (arrays['tz'] > 0)):
        issues.append('外周带与移行带不能重叠')
    if np.any(((arrays['pz'] > 0) | (arrays['tz'] > 0)) & (arrays['wg'] == 0)):
        issues.append('分区不能超出完整前列腺范围')
    if strict and issues:
        raise HTTPException(422, f"{item.get('kind', '').upper()}：{'；'.join(issues)}")
    reference = images['wg']
    # NIfTI RAS -> the LPS grid used by existing result validators and viewers.
    affine = np.diag([-1., -1., 1., 1.]) @ reference.affine
    spacing = np.linalg.norm(affine[:3, :3], axis=0)
    return {'voxel_counts': counts, 'topology_valid': not issues, 'issues': issues,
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


def _apply_changes(root: Path, source: dict, changes) -> int:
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
    for zone, binary in [('wg', labels > 0), ('pz', labels == 2), ('tz', labels == 3)]:
        original = images[zone]
        header = original.header.copy()
        header.set_data_dtype(np.uint8)
        header.set_slope_inter(1, 0)
        image = original.__class__(binary.astype(np.uint8), original.affine, header=header)
        nib.save(image, str(_inside(root, source['masks'][zone])))
    return count


def _remove_created(path: Path | None, allowed_parent: Path | None):
    if path is None or allowed_parent is None:
        return
    resolved, parent = path.resolve(), allowed_parent.resolve()
    if resolved != parent and resolved.is_relative_to(parent) and resolved.is_dir():
        shutil.rmtree(resolved)


def _replace_masks(root: Path, source: dict, paths: dict) -> int:
    changed = 0
    for zone in ZONES:
        target = _inside(root, source['masks'][zone])
        original, replacement = nib.load(str(target), mmap=False), nib.load(str(paths[zone]), mmap=False)
        if replacement.ndim != 3 or replacement.shape != original.shape or not np.allclose(replacement.affine, original.affine, atol=1e-4, rtol=0):
            raise HTTPException(422, f'{zone.upper()} 标注与原影像的尺寸或空间坐标不一致')
        if replacement.get_data_dtype() != np.dtype('uint8'):
            raise HTTPException(422, f'{zone.upper()} 标注必须使用 8 位二值格式')
        # Decode each gzip once; repeated proxy slicing would repeatedly decompress a large volume.
        original_array = np.asanyarray(original.dataobj)
        replacement_array = np.asanyarray(replacement.dataobj)
        for index in range(original.shape[2]):
            incoming = replacement_array[:, :, index]
            if not np.isin(incoming, [0, 1]).all():
                raise HTTPException(422, f'{zone.upper()} 必须为二值标注')
            changed += int(np.count_nonzero(incoming != original_array[:, :, index]))
        header = original.header.copy()
        header.set_data_dtype(np.uint8)
        header.set_slope_inter(1, 0)
        nib.save(original.__class__(replacement_array, original.affine, header=header), str(target))
        del original_array, replacement_array, incoming
    if not changed:
        raise HTTPException(422, '没有需要保存的标注变化')
    return changed


def save_revision(db, request, user, examination_id, payload, replacement_paths=None):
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
    pending = parent / f'.pending-{uuid4().hex}'
    destination = parent / 'revision-1'
    published = committed = False
    try:
        # Resolve the final location against the configured volume before creating anything.
        storage.relative_path(original.volume_id, destination)
        parent.mkdir(parents=True, exist_ok=False)
        pending.mkdir()
        registered = _copy_artifacts(original, pending)
        all_sources = list(result.get('alignment') or []) if phase == 'alignment' else [result['segmentation']]
        edited = next(value for value in all_sources if value.get('kind') == payload.kind)
        changed_paths = {_inside(pending, path) for path in edited.get('masks', {}).values()}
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
        changed_count = (_replace_masks(pending, edited, replacement_paths) if replacement_paths is not None
            else _apply_changes(pending, edited, payload.changes))
        for item in all_sources:
            item['validation'] = _validate_masks(pending, item, strict=False)
        timestamp = now()
        revision = {'edited_from_job_id': original.id, 'source_id': payload.base_source_id,
            'kind': payload.kind, 'changed_voxels': changed_count, 'edited_by': user.id,
            'edited_at': timestamp.isoformat(), 'index_order': 'nifti_x_fast',
            'labels': {'0': 'background', '1': 'wg_only', '2': 'pz', '3': 'tz'}}
        result.update(review_status='pending', edited_from_job_id=original.id, edited_by=user.id,
            edited_at=timestamp.isoformat(), edits=[*(result.get('edits') or []), revision])
        result.pop('confirmed_by', None); result.pop('confirmed_at', None)
        for item in affected:
            item['metadata'] = {**item.get('metadata', {}), 'manual_revision': revision}
        write_json(pending / 'edits' / f'{job_no}.json', revision)
        result['artifacts'] = artifact_index(pending)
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
        db.commit()
        committed = True
        return {'job_id': job.id, 'source_id': f'job-{job.id}-{payload.kind}',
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
