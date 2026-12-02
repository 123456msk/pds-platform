"""Publish changed mask files together by switching the job’s artifact references."""
from copy import deepcopy
from pathlib import Path
import hashlib
import json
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
from app.modules.analysis.pipeline import ANALYSIS_MASK_VALIDATION_VERSION
from app.modules.analysis.prostate_location import locate_prostate
from app.modules.analysis.workflow import current_jobs
from .api import artifact_path, exam_record, job_sources, result_mask_zones, result_sources
from .mask_extent import display_layer_counts, source_layer_counts


def _inside(root: Path, relative: str) -> Path:
    if not isinstance(relative, str) or not relative:
        raise HTTPException(409, '分析产物清单不完整，请重新分析')
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()) or path == root.resolve():
        raise HTTPException(409, '分析产物路径无效')
    return path


MASK_VALIDATION_VERSION = 2


def _mask_layers(phase: str, item: dict) -> tuple[str, ...]:
    zones = result_mask_zones(phase, item['kind'])
    paths = item.get('masks', {})
    if set(paths) != set(zones) or len(set(paths.values())) != len(zones):
        raise HTTPException(409, f"结果必须包含 {'、'.join(zone.upper() for zone in zones)} 独立掩膜")
    return zones


def _reference_image(root: Path, item: dict):
    image = nib.load(str(_inside(root, item['image'])), mmap=False)
    if image.ndim not in (3, 4) or not all(image.shape[:3]):
        raise HTTPException(422, '标注需要三维空间影像')
    if not np.isfinite(image.affine).all() or abs(np.linalg.det(image.affine[:3, :3])) < 1e-12:
        raise HTTPException(422, '影像空间坐标无效')
    return image


def _matches_grid(mask, image, *, verify_physical=False):
    if mask.ndim != 3 or mask.shape != image.shape[:3]:
        return False
    if verify_physical:
        from app.modules.imaging.spatial import describe_image
        if image.ndim != 3 and (image.ndim != 4 or image.shape[3] != 1):
            return False
        try:
            mask_grid, image_grid = describe_image(mask), describe_image(image)
        except ValueError:
            return False
        return (mask_grid['spatial_verified'] and image_grid['spatial_verified']
                and np.allclose(mask_grid['affine_lps'], image_grid['affine_lps'], atol=1e-4, rtol=0))
    return np.allclose(mask.affine, image.affine, atol=1e-4, rtol=0)


def _load_masks(root: Path, item: dict, zones: tuple[str, ...]) -> tuple[dict, dict]:
    image = _reference_image(root, item)
    images, arrays = {}, {}
    for zone in zones:
        mask = nib.load(str(_inside(root, item['masks'][zone])), mmap=False)
        if not _matches_grid(mask, image, verify_physical=zones == ('wg',)):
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


def _validate_masks(root: Path, item: dict, zones: tuple[str, ...], *, loaded=None, layer_counts=None) -> dict:
    images, arrays = loaded if loaded is not None else _load_masks(root, item, zones)
    if layer_counts is None:
        counts = {zone: int(np.count_nonzero(array)) for zone, array in arrays.items()}
    else:
        counts = {zone: int(layers.sum()) for zone, layers in layer_counts.items()}
    reference = images['wg']
    # NIfTI RAS -> the LPS grid used by existing result validators and viewers.
    affine = np.diag([-1., -1., 1., 1.]) @ reference.affine
    spacing = np.linalg.norm(affine[:3, :3], axis=0)
    issues = ['CT 完整前列腺掩膜为空'] if zones == ('wg',) and not counts['wg'] else []
    return {'mask_validation_version': MASK_VALIDATION_VERSION,
        'voxel_counts': counts, 'issues': issues,
        'grid': {'size': list(reference.shape), 'spacing': spacing.tolist(),
        'origin_lps': affine[:3, 3].tolist(), 'direction_lps': (affine[:3, :3] / spacing).ravel().tolist()}}


def _verify_mask_version(path: Path, digest: str | None):
    try:
        matches = bool(digest) and cached_sha256(path) == digest
    except (OSError, ValueError):
        matches = False
    if not matches:
        raise HTTPException(409, '原结果文件已变化，请重新打开阅片工作台')


def _unchanged_validation(root: Path, item: dict, zones: tuple[str, ...], artifacts: dict) -> dict:
    """Reuse binary counts only for the same immutable mask bytes and grid."""
    paths = {zone: _inside(root, item['masks'][zone]) for zone in zones}
    digests = {zone: (artifacts.get(item['masks'][zone]) or {}).get('sha256') for zone in zones}
    for zone, path in paths.items():
        _verify_mask_version(path, digests[zone])
    previous = item.get('validation') or {}
    if (previous.get('mask_validation_version') != MASK_VALIDATION_VERSION
            and previous.get('analysis_mask_validation_version') != ANALYSIS_MASK_VALIDATION_VERSION):
        return _validate_masks(root, item, zones)
    counts = previous.get('voxel_counts') or {}
    validated = previous.get('artifact_sha256') or {}
    if counts.keys() != set(zones) or any(validated.get(zone) != digests[zone] for zone in zones):
        return _validate_masks(root, item, zones)
    image = _reference_image(root, item)
    for zone, path in paths.items():
        mask = nib.load(str(path), mmap=False)
        if not _matches_grid(mask, image, verify_physical=zones == ('wg',)):
            raise HTTPException(422, f'{zone.upper()} 标注与影像的尺寸或空间坐标不一致')
    issues = ['CT 完整前列腺掩膜为空'] if zones == ('wg',) and not counts['wg'] else []
    return {**previous, 'issues': issues}


def validate_revision_for_confirmation(job):
    """Confirm that the saved binary layers match their reference image grid."""
    phase = (job.result or {}).get('phase')
    if phase not in {'segmentation', 'alignment'}:
        return
    if not job.output_path:
        raise HTTPException(409, '结果文件缺失，请重新执行分析')
    try:
        root = storage.absolute_path(job.volume_id, job.output_path)
        sources = job_sources(job)
        if not sources:
            raise HTTPException(409, '结果影像清单缺失')
        for source in sources:
            validation = _validate_masks(root, source, _mask_layers(phase, source))
            if validation['issues']:
                raise HTTPException(422, '；'.join(validation['issues']))
    except (OSError, ValueError, nib.filebasedimages.ImageFileError, storage.StorageError):
        raise HTTPException(422, '结果文件不可读取或空间信息无效，请重新打开检查') from None


def _write_mask(target, original, array):
    header = original.header.copy()
    header.set_data_dtype(np.uint8)
    header.set_slope_inter(1, 0)
    nib.save(original.__class__(array, original.affine, header=header), str(target))


def _apply_changes(root: Path, source: dict, zones: tuple[str, ...], changes):
    if zones == ('wg',):
        if any(change.label > 1 for change in changes):
            raise HTTPException(422, 'CT 完整前列腺仅支持背景和前列腺标签')
        return _apply_mask_patch(root, source, zones, {'wg': changes})
    images, arrays = _load_masks(root, source, zones)
    indices = np.fromiter((change.index for change in changes), dtype=np.int64, count=len(changes))
    values = np.fromiter((change.label for change in changes), dtype=np.uint8, count=len(changes))
    if np.any(indices >= arrays['wg'].size):
        raise HTTPException(422, '标注差异索引超出三维体积范围')
    if len(np.unique(indices)) != len(indices):
        raise HTTPException(422, '同一体素不能在一次保存中出现重复差异')
    # Legacy clients send a single merged label per voxel. Decode that label
    # only where edited so other voxels retain their independent mask values.
    originals = {zone: arrays[zone].ravel(order='F')[indices] for zone in zones}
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


def _apply_mask_patch(root: Path, source: dict, zones: tuple[str, ...], masks):
    if not masks.keys() <= set(zones):
        raise HTTPException(422, '标注差异包含当前结果中没有的掩膜图层')
    images, arrays = _load_masks(root, source, zones)
    changed, updated_zones = 0, set()
    for zone, changes in masks.items():
        original = arrays[zone]
        flat = original.ravel(order='F')
        indices = np.fromiter((change.index for change in changes), dtype=np.int64, count=len(changes))
        values = np.fromiter((change.label for change in changes), dtype=np.uint8, count=len(changes))
        if np.any(indices >= flat.size) or len(np.unique(indices)) != len(indices):
            raise HTTPException(422, '同一掩膜的标注差异索引存在重复或超出三维体积范围')
        count = int(np.count_nonzero(flat[indices] != values))
        if count:
            updated = original.copy(order='F')
            updated.ravel(order='F')[indices] = values
            arrays[zone] = updated
            updated_zones.add(zone)
            changed += count
    if not changed:
        raise HTTPException(422, '没有需要保存的标注变化')
    return changed, images, arrays, updated_zones


def _replace_masks(root: Path, source: dict, zones: tuple[str, ...], paths: dict):
    if set(paths) != set(zones):
        raise HTTPException(422, f"请提供 {'、'.join(zone.upper() for zone in zones)} NIfTI 掩膜文件")
    image = _reference_image(root, source)
    changed, images, arrays, updated_zones = 0, {}, {}, set()
    for zone in zones:
        target = _inside(root, source['masks'][zone])
        try:
            original, replacement = nib.load(str(target), mmap=False), nib.load(str(paths[zone]), mmap=False)
        except (OSError, ValueError, nib.filebasedimages.ImageFileError):
            raise HTTPException(422, f'{zone.upper()} NIfTI 掩膜文件不可读取') from None
        if any(not _matches_grid(mask, image, verify_physical=zones == ('wg',)) for mask in (original, replacement)):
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


def _refresh_localization(result: dict, root: Path, source: dict, labels: np.ndarray, updated_zones: set):
    from app.modules.imaging.spatial import describe_image

    kind = source['kind']
    key = 'ct_localization' if kind == 'ct' else 'mri_localization'
    previous = result.get(key) or {}
    metadata = previous.get('metadata') or {}
    if ('wg' not in updated_zones and previous.get('start_head_to_foot') is not None
            and previous.get('centroid_lps_mm') is not None
            and metadata.get('localization_method') == 'largest_connected_component'
            and metadata.get('connectivity') == 6):
        return
    if not source.get('series_id'):
        return
    try:
        geometry = describe_image(_reference_image(root, source))
    except ValueError:
        return
    if not geometry['spatial_verified']:
        return
    location = locate_prostate(labels, geometry, source['series_id'], kind)
    if location is None:
        result.pop(key, None)
    else:
        result[key] = {**previous, **location,
            'metadata': {**metadata, **location['metadata']}}


def _refresh_mapped_coverage(result: dict, source: dict, labels: np.ndarray, geometry: dict, *, axial_counts=None):
    from app.modules.imaging.spatial import validate_range

    kind = source['kind']
    if not geometry['spatial_verified']:
        raise HTTPException(422, '影像空间信息无效，请重新打开对齐结果')
    axis = geometry['anatomical_axes']['axial']['axis']
    if axial_counts is None:
        axial_counts = np.any(labels, axis=tuple(other for other in range(3) if other != axis))
    occupied = np.flatnonzero(axial_counts)
    if not occupied.size:
        raise HTTPException(422, f'{kind.upper()} 完整前列腺掩膜为空，请保留前列腺标注后再保存')
    native = {'axis': axis, 'start': int(occupied[0]), 'end': int(occupied[-1])}
    source['metadata'] = {**source.get('metadata', {}), 'analysis_range': native}
    # The downstream RangeSelection input has fields for MRI, CT and PET.
    # Each target, including 4D DWI, keeps its own spatial coverage below.
    if kind in {'t2w', 'ct', 'pet'}:
        key = 'mri' if kind == 't2w' else kind
        result.setdefault('ranges', {})[key] = [native['start'], native['end']]
    result.setdefault('mapped_mask_ranges', {})[kind] = validate_range(
        {**native, 'grid_id': geometry['grid_id']}, geometry)['head_to_foot_range']


def lock_editable_job(db, examination_id, job_id):
    exam = exam_record(db, examination_id, lock=True)
    if (exam.workflow or {}).get('archived_report_id'):
        raise HTTPException(409, '检查已归档，不能修改标注')
    service.ensure_analysis_idle(db, examination_id)
    imports = db.scalar(select(func.count()).select_from(ImportJob).where(
        ImportJob.examination_id == examination_id, ImportJob.status.in_(service.ACTIVE_IMPORTS)))
    if imports:
        raise HTTPException(409, '影像正在导入，请等待结束后修改标注')
    chain, _ = current_jobs(db, exam, summaries=True)
    original = db.scalar(select(AnalysisJob).where(AnalysisJob.id == job_id).with_for_update()
        .execution_options(populate_existing=True))
    if original is None or original.examination_id != examination_id:
        raise HTTPException(404, '分析结果不存在或不属于本次检查')
    phase = (original.input_snapshot or {}).get('phase')
    if phase not in {'segmentation', 'alignment'} or original.status != 'succeeded':
        raise HTTPException(409, '仅能修改已完成的分割或对齐结果')
    if phase not in chain or chain[phase].id != original.id:
        raise HTTPException(409, '当前结果已有新版本，请刷新后重新修改')
    return exam, original, phase


def _count_layers(labels, axis):
    if axis == 2 and labels.flags.f_contiguous:
        # Each axial slab is contiguous on disk. A flat count avoids the
        # full-volume Boolean temporary that count_nonzero(axis=...) creates.
        return np.fromiter((np.count_nonzero(labels[:, :, index]) for index in range(labels.shape[2])),
                           dtype=np.int64, count=labels.shape[2])
    return np.count_nonzero(labels, axis=tuple(i for i in range(3) if i != axis))


def _edited_display_counts(result, source, root, geometry, layer_counts, supplied):
    if not geometry['spatial_verified']:
        return None
    current = sum(layer_counts.values())
    if supplied is not None:
        try:
            reported = json.loads(supplied)
        except (ValueError, RecursionError):
            reported = None
        if (not isinstance(reported, list) or len(reported) != len(current)
                or any(type(count) is not int or not 0 <= count <= int(limit)
                       for count, limit in zip(reported, current))):
            raise HTTPException(422, '显示层面计数与掩膜不一致，请重新打开阅片')
        if result.get('phase') == 'segmentation':
            return reported
    if result.get('phase') != 'segmentation':
        return current.tolist()
    # With a patch or an older upload client, inherit the excluded model noise
    # and apply the actual net change in each slice of the original mask files.
    paths = {zone: _inside(root, path) for zone, path in source['masks'].items()}
    raw = source_layer_counts(geometry, paths)
    prior = display_layer_counts(result, source, geometry, _inside(root, source['image']), paths, raw)
    return np.maximum(0, current - (raw - prior)).tolist()


def save_revision(db, request, user, examination_id, payload, replacement_paths=None, *, mask_changes=None,
                  display_counts=None):
    """Keep the same job and write only the masks whose voxels changed."""
    exam, original, phase = lock_editable_job(db, examination_id, payload.job_id)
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
    geometry = describe_path(image_path)
    content_id = next((entry.get('sha256') for entry in result.get('artifacts', [])
                       if entry.get('path') == source['image']), None)
    if (payload.base_grid_id != geometry['grid_id'] or not content_id
            or payload.base_image_content_id != content_id):
        raise HTTPException(409, '影像空间或文件版本已更新，请重新打开结果后修改标注')

    zones = _mask_layers(phase, source)
    mask_paths = source['masks']
    all_sources = result_sources(result)
    edited = next(value for value in all_sources if value.get('kind') == payload.kind)
    artifacts_by_path = {entry['path']: entry for entry in result.get('artifacts', [])}
    for relative in mask_paths.values():
        _verify_mask_version(_inside(root, relative), (artifacts_by_path.get(relative) or {}).get('sha256'))
    if replacement_paths is not None:
        changed_count, images, arrays, updated_zones = _replace_masks(root, edited, zones, replacement_paths)
    elif mask_changes is not None:
        changed_count, images, arrays, updated_zones = _apply_mask_patch(root, edited, zones, mask_changes)
    else:
        changed_count, images, arrays, updated_zones = _apply_changes(root, edited, zones, payload.changes)
    layer_counts = None
    if geometry['spatial_verified']:
        axis = geometry['head_to_foot']['axis']
        layer_counts = {zone: _count_layers(array, axis) for zone, array in arrays.items()}
    edited_validation = _validate_masks(root, edited, zones, loaded=(images, arrays), layer_counts=layer_counts)
    if edited_validation['issues']:
        raise HTTPException(422, '；'.join(edited_validation['issues']))
    counts = _edited_display_counts(result, edited, root, geometry, layer_counts, display_counts)
    if phase == 'segmentation':
        _refresh_localization(result, root, edited, arrays['wg'], updated_zones)
    elif (result.get('alignment_method') == 'centroid_translation'
            and payload.kind in {'t2w', 'ct', 'pet', 'dwi', 'adc'} and 'wg' in updated_zones):
        _refresh_mapped_coverage(result, edited, arrays['wg'], geometry,
                                 axial_counts=layer_counts['wg'] if layer_counts is not None else None)

    revision_id = secrets.token_hex(8)
    timestamp = now()
    revision = {'id': revision_id, 'source_id': payload.base_source_id,
        'kind': payload.kind, 'changed_voxels': changed_count, 'edited_by': user.id,
        'edited_at': timestamp.isoformat(), 'index_order': 'nifti_x_fast'}
    if mask_changes is not None:
        revision.update(edit_format='binary_mask_patch', mask_zones=sorted(updated_zones))
    else:
        revision['labels'] = {'0': '背景', '1': '完整前列腺'} if zones == ('wg',) else {
            '0': '背景', '1': '仅完整前列腺', '2': '外周带', '3': '移行带'}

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
            if item is edited:
                validation = edited_validation
            else:
                other_zones = _mask_layers(phase, item)
                validation = (_validate_masks(root, item, other_zones) if affected
                              else _unchanged_validation(root, item, other_zones, artifacts_by_path))
            if affected:
                item['masks'] = {zone: updated_paths.get(relative, relative) for zone, relative in item['masks'].items()}
                for zone, relative in item['masks'].items():
                    if item is not edited and relative in updated_paths.values():
                        target = nib.load(work / Path(relative).name)
                        if not _matches_grid(target, _reference_image(root, item)):
                            raise HTTPException(422, '修订标注与引用影像的空间坐标不一致')
                        validation['voxel_counts'][zone] = int(np.count_nonzero(_binary_mask(target, zone)))
                item['metadata'] = {**item.get('metadata', {}), 'manual_revision': revision}
                if item is edited and counts is not None:
                    item['metadata']['display_coverage'] = {'grid_id': geometry['grid_id'],
                        'masks': dict(item['masks']), 'occupied_counts': counts}
            validation['artifact_sha256'] = {role: artifacts_by_path[relative]['sha256']
                for role, relative in {'image': item['image'], **item['masks']}.items()}
            item['validation'] = validation
        result.update(review_status='not_required', edited_by=user.id, edited_at=timestamp.isoformat(),
            edits=[*(result.get('edits') or []), revision], revision=revision, artifacts=list(artifacts_by_path.values()))
        result.pop('confirmed_by', None)
        result.pop('confirmed_at', None)
        original.stage = '人工标注已保存'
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
        'review_status': 'not_required', 'mask_revision': revision_id, 'is_current': True, 'can_confirm': can_confirm, 'workflow': workflow,
        'validation_issues': [{'kind': item.get('kind'), 'issues': item['validation']['issues']}
            for item in all_sources if item['validation']['issues']]}
