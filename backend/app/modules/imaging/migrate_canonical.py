"""Explicit, resumable canonical-grid migration; original arrays stay immutable.

Stop API/workers first. Default is a read-only plan; use --apply to publish.
Images/sidecars and job views are prepared in private directories and renamed
atomically before a single DB transaction switches all references. A failed DB
transaction leaves reusable new files, never a partially rewritten old result.
"""
from copy import deepcopy
from pathlib import Path
from hashlib import sha256 as text_sha256
from uuid import uuid4
import argparse
import json
import os
import shutil

import numpy as np
import SimpleITK as sitk
from sqlalchemy import select, func
from pds_image_standardizer import transform_range

from app.core import storage
from app.models import AnalysisJob, Examination, ImagingSeries, ImagingStudy, ImportJob, now
from app.modules.analysis.artifacts import sha256, write_json, artifact_index
from app.modules.analysis.geometry import spatial_image, expand_mask, write_image, same_grid
from .spatial import CONTRACT_VERSION, validate_range
from .storage import model_input_metadata, model_input_metadata_path, series_name, write_manifest
from .standardization import standardize, canonicalize_sitk


def _inside(root, value):
    if not isinstance(value, str) or not value:
        raise ValueError('分析产物路径无效，迁移已停止')
    result = (root / value).resolve()
    if not result.is_relative_to(root.resolve()) or not result.is_file():
        raise ValueError('分析产物路径无效，迁移已停止')
    return result


def _fingerprint(value):
    return text_sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str,
        separators=(',', ':')).encode()).hexdigest()


def _copy_immutable(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        if sha256(source) != sha256(target):
            raise ValueError('迁移目标已存在且内容不同')
        return
    try:
        os.link(source, target)
    except OSError:
        with source.open('rb') as incoming, target.open('xb') as outgoing:
            shutil.copyfileobj(incoming, outgoing)


def _verify_artifacts(root, result):
    if not result.get('artifacts'):
        raise ValueError('历史结果缺少带校验值的产物清单，不能自动迁移')
    for entry in result.get('artifacts') or []:
        path = _inside(root, entry.get('path'))
        if not entry.get('sha256') or sha256(path) != entry['sha256']:
            raise ValueError('历史/迁移结果文件校验失败，未发布')


def _mapped_range(value, prepared):
    value = dict(value)
    mapping = prepared.get('mapping')
    source_grid = prepared.get('source_grid') or {}
    if value.get('grid_id') and source_grid.get('grid_id') and value['grid_id'] != source_grid['grid_id']:
        raise ValueError('历史范围的网格标识与原分析输入不一致')
    result = transform_range(value, mapping) if mapping else {
        'start': value['start'], 'end': value['end'], 'axis': value.get('axis', 2)}
    result['grid_id'] = prepared['metadata']['geometry']['grid_id']
    validate_range(result, prepared['metadata']['geometry'])
    return result


def _map_ranges(ranges, changes):
    result = deepcopy(ranges or {})
    axes = result.setdefault('provenance', {}).setdefault('native_axes', {})
    for kind, key in [('t2w', 'mri'), ('ct', 'ct'), ('pet', 'pet')]:
        pair = result.get(key)
        if pair is not None and kind in changes:
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                raise ValueError('历史范围记录无效')
            chosen = _mapped_range({'start': pair[0], 'end': pair[1], 'axis': axes.get(kind, 2)}, changes[kind])
            result[key] = [chosen['start'], chosen['end']]
            axes[kind] = chosen['axis']
    result['provenance']['spatial_contract'] = CONTRACT_VERSION
    for kind, item in changes.items():
        axes[kind] = item['metadata']['geometry']['anatomical_axes']['axial']['axis']
    return result


def _bind_snapshot(original, prepared):
    checksum = original.get('sha256')
    current_hash = prepared['metadata']['standardization']['output_sha256']
    if checksum == current_hash:
        mapping = None
    elif checksum and checksum == prepared['source_sha256']:
        mapping = prepared['metadata']['standardization']
    else:
        raise ValueError('历史分析与迁移源影像不一致，不能自动套用空间转换')
    return {**prepared, 'mapping': mapping,
        'source_grid': (original.get('model_input_metadata') or {}).get('geometry', {})}


def _validate_lineage(db, jobs, prepared):
    for job in jobs:
        for parent_id in {job.input_snapshot.get('parent_job_id'), (job.result or {}).get('edited_from_job_id')} - {None}:
            parent = db.get(AnalysisJob, parent_id)
            if parent is None or parent.examination_id != job.examination_id or parent.status != 'succeeded' or parent.id >= job.id:
                raise ValueError('历史任务的父任务或修订来源无效，迁移已停止')
            old, new = parent.input_snapshot.get('series', {}), job.input_snapshot.get('series', {})
            if not old or any(kind not in new or old[kind].get('series_id') != new[kind].get('series_id') for kind in old):
                raise ValueError('历史任务与父任务的原始输入不一致，迁移已停止')
            for kind, value in old.items():
                item = prepared.get(value.get('series_id'))
                if item is None:
                    raise ValueError('历史父任务引用的影像缺失')
                # Partially completed older migrations can have a canonical
                # parent and a native child; both must bind to the same input.
                _bind_snapshot(value, item)
                _bind_snapshot(new[kind], item)


def _prepare_job(job, prepared):
    result, snapshot = deepcopy(job.result), deepcopy(job.input_snapshot)
    original_root = storage.absolute_path(job.volume_id, job.output_path).resolve()
    if not original_root.is_dir():
        raise ValueError('历史任务结果目录不存在')
    _verify_artifacts(original_root, result)
    changes = {}
    for kind, original in snapshot.get('series', {}).items():
        item = prepared.get(original.get('series_id'))
        if item is None:
            raise ValueError('分析引用的影像已不存在，保留旧结果并停止自动迁移')
        changes[kind] = _bind_snapshot(original, item)
        original.update(nifti_path=item['relative'], sha256=item['metadata']['standardization']['output_sha256'],
            shape=item['metadata']['shape'], volume_id=item['volume_id'], model_input_metadata=item['metadata'])
    if not changes:
        raise ValueError('历史任务缺少原始输入记录，不能自动迁移')
    fingerprint = _fingerprint({'snapshot': job.input_snapshot, 'result': job.result,
        'targets': {kind: item['metadata']['standardization']['output_sha256'] for kind, item in changes.items()}})
    view = original_root / 'canonical_v3'
    if view.exists():
        manifest = view / 'manifest.json'
        if not manifest.is_file():
            raise ValueError('迁移结果目录不完整，未覆盖已有文件')
        cached = json.loads(manifest.read_text(encoding='utf-8'))
        if cached.get('storage_migration', {}).get('source_fingerprint') != fingerprint:
            raise ValueError('已准备的迁移结果与当前历史记录不一致')
        _verify_artifacts(view, cached)
        state = json.loads((view / '.migration-state.json').read_text(encoding='utf-8'))
        if state.get('source_fingerprint') != fingerprint:
            raise ValueError('迁移快照与结果不一致')
        return state['snapshot'], cached, view
    staging = original_root / f'.canonical_v3-{uuid4().hex}'
    staging.mkdir()
    # Unreferenced side products remain in the old directory. Copy only the
    # non-image audit/model artifacts into the new view; old masks stay intact.
    for entry in result.get('artifacts') or []:
        path = _inside(original_root, entry['path'])
        if not path.name.lower().endswith(('.nii', '.nii.gz')):
            _copy_immutable(path, staging / 'previous_artifacts' / entry['path'])
    items = ([result['segmentation']] if result.get('segmentation') else []) + list(result.get('alignment') or [])
    for index, item in enumerate(items):
        kind = item['kind']
        prepared_image = changes.get(kind)
        if prepared_image is None or item.get('series_id') != prepared_image['series_id']:
            raise ValueError('历史 mask 与所记录输入序列不一致')
        old_image = spatial_image(_inside(original_root, item['image']))
        reference = spatial_image(prepared_image['target'])
        image_target = staging / 'inputs' / f'{kind}.nii.gz'
        _copy_immutable(prepared_image['target'], image_target)
        masks, counts = {}, {}
        for zone, relative in item['masks'].items():
            source = _inside(original_root, relative)
            original = spatial_image(source)
            values = sitk.GetArrayViewFromImage(original)
            if not same_grid(original, old_image) or not np.isin(values, [0, 1]).all():
                raise ValueError('历史 mask 不是与其影像同网格的二值掩膜，未迁移')
            before_count = int(np.count_nonzero(values))
            counts[zone] = before_count
            full = expand_mask(canonicalize_sitk(original), reference)
            if int(np.count_nonzero(sitk.GetArrayViewFromImage(full))) != before_count:
                raise ValueError('掩膜体素数在迁移时变化，未发布')
            path = staging / f'result-{index}' / kind / f'{zone}.nii.gz'
            write_image(full, path)
            masks[zone] = path.relative_to(staging).as_posix()
        metadata = deepcopy(item.get('metadata') or {})
        range_name = {'t2w': 'mri', 'ct': 'ct', 'pet': 'pet'}.get(kind)
        pair = (result.get('ranges') or {}).get(range_name)
        if metadata.get('analysis_range'):
            metadata['analysis_range'] = _mapped_range(metadata['analysis_range'], prepared_image)
        elif pair is not None and job.input_snapshot.get('phase') != 'segmentation':
            axis = (result.get('ranges', {}).get('provenance', {}).get('native_axes') or {}).get(kind, 2)
            metadata['analysis_range'] = _mapped_range({'start': pair[0], 'end': pair[1], 'axis': axis}, prepared_image)
        if metadata.get('ranges'):
            metadata['ranges'] = _map_ranges(metadata['ranges'], changes)
        if metadata.get('mask_source_range'):
            metadata['mask_source_range'] = _mapped_range(metadata['mask_source_range'], changes['t2w'])
        input_metadata = prepared_image['metadata']
        intensity = input_metadata.get('intensity', {}).get('space', 'unknown')
        if input_metadata.get('source_format') == 'dicom':
            intensity = ('pet_bqml' if input_metadata.get('dicom_intensity', {}).get('units') == ['BQML'] else 'pet_rescaled') if kind == 'pet' else 'ct_hu' if kind == 'ct' else 'mr_signal'
        grid = {'size': list(reference.GetSize()), 'spacing': list(reference.GetSpacing()),
            'origin_lps': list(reference.GetOrigin()), 'direction_lps': list(reference.GetDirection())}
        metadata.update(mask_output_grid='full_standard_image', spatial_contract=CONTRACT_VERSION,
            source_grid_migration='lossless_axis_reorder_and_zero_padding', intensity_space=intensity,
            output_grid={**grid, 'spacing_mm': grid['spacing']})
        item.update(image=image_target.relative_to(staging).as_posix(), masks=masks, metadata=metadata,
            validation={**(item.get('validation') or {}), 'voxel_counts': counts, 'grid': grid})
    for kind, key in [('t2w', 'mri_range'), ('ct', 'ct_range')]:
        if snapshot.get(key):
            snapshot[key] = _mapped_range(snapshot[key], changes[kind])
            snapshot.setdefault('range_geometry', {})[key] = validate_range(snapshot[key], changes[kind]['metadata']['geometry'])
    result['ranges'] = _map_ranges(result.get('ranges'), changes)
    previous_contract = snapshot.get('spatial_contract')
    # Storage migration is not registration validation. Legacy aligned results
    # remain viewable, but a fresh alignment and confirmation are required.
    snapshot['spatial_contract'] = CONTRACT_VERSION if snapshot.get('phase') == 'segmentation' else 'historical-canonical-view-only'
    result['storage_migration'] = {'contract': CONTRACT_VERSION, 'previous_contract': previous_contract,
        'created_at': now().isoformat(), 'original_artifacts_retained': True,
        'original_output_path': job.output_path, 'source_fingerprint': fingerprint,
        'registration_revalidated': False}
    result['artifacts'] = artifact_index(staging)
    write_json(staging / '.migration-state.json', {'source_fingerprint': fingerprint, 'snapshot': snapshot})
    write_json(staging / 'manifest.json', result)
    staging.rename(view)
    return snapshot, result, view


def _prepare_series(row):
    source = storage.absolute_path(row.volume_id, row.nifti_path)
    metadata = model_input_metadata(row)
    if metadata.get('spatial_contract') == CONTRACT_VERSION:
        record = metadata.get('standardization') or {}
        if record.get('output_sha256') != sha256(source):
            raise ValueError('标准影像校验失败')
        return {'series_id': row.id, 'volume_id': row.volume_id, 'target': source,
            'relative': row.nifti_path, 'metadata': metadata, 'source_sha256': record.get('source_sha256')}
    source_hash = sha256(source)
    original = storage.absolute_path(row.volume_id, row.relative_path)
    original_hash = sha256(original)
    directory = source.parent / 'canonical_lpi_v3' / f'{series_name(row)}-{source_hash[:16]}'
    target = directory / f'{series_name(row)}.nii.gz'
    sidecar = model_input_metadata_path(target)
    if directory.exists():
        if not target.is_file() or not sidecar.is_file():
            raise ValueError('标准化目标目录不完整，未覆盖已有文件')
        ready = json.loads(sidecar.read_text(encoding='utf-8'))
        record = ready.get('standardization', {})
        if record.get('source_sha256') != source_hash or record.get('output_sha256') != sha256(target):
            raise ValueError('未完成迁移的目标文件与来源不一致')
        if ready.get('migration', {}).get('original_sha256') != original_hash:
            raise ValueError('原始归档已变化，迁移未继续')
    else:
        staging = directory.with_name(f'.{directory.name}-{uuid4().hex}')
        staging.mkdir(parents=True)
        pending_image = staging / target.name
        ready = standardize(source, pending_image, metadata)
        if sha256(source) != source_hash or sha256(original) != original_hash:
            raise ValueError('原始文件发生变化，未发布迁移结果')
        ready['migration'] = {'previous_nifti_path': row.nifti_path, 'original_sha256': original_hash,
            'original_preserved': True, 'created_at': now().isoformat()}
        write_json(model_input_metadata_path(pending_image), ready)
        staging.rename(directory)  # The image and provenance become visible together.
    return {'series_id': row.id, 'volume_id': row.volume_id, 'target': target,
        'relative': storage.relative_path(row.volume_id, target), 'metadata': ready, 'source_sha256': source_hash}


def migrate_examination(db, examination_id, *, apply=False):
    exam = db.scalar(select(Examination).where(Examination.id == examination_id).with_for_update())
    if not exam:
        raise ValueError('检查不存在')
    for model, statuses in [(AnalysisJob, ['queued', 'running']), (ImportJob, ['uploading', 'queued', 'parsing'])]:
        if db.scalar(select(func.count()).select_from(model).where(model.examination_id == exam.id, model.status.in_(statuses))):
            raise ValueError('检查有运行中任务，不能迁移')
    series = list(db.scalars(select(ImagingSeries).join(ImagingStudy).where(ImagingStudy.examination_id == exam.id)))
    jobs = list(db.scalars(select(AnalysisJob).where(AnalysisJob.examination_id == exam.id,
        AnalysisJob.status == 'succeeded').order_by(AnalysisJob.id)))
    planned = [r for r in series if r.conversion_status == 'ready' and r.nifti_path]
    pending = [r for r in planned if model_input_metadata(r).get('spatial_contract') != CONTRACT_VERSION]
    pending_jobs = [j for j in jobs if j.input_snapshot.get('spatial_contract') != CONTRACT_VERSION
        and (j.result or {}).get('storage_migration', {}).get('contract') != CONTRACT_VERSION]
    info = {'examination_id': exam.id, 'series_to_convert': [r.id for r in pending],
        'jobs_to_convert': [j.id for j in pending_jobs], 'successful_jobs': len(jobs), 'applied': False}
    if not apply:
        return info
    root = storage.exam_dir('v01', exam.patient_id, exam.id, exam.exam_date)
    backup = root / 'maintenance' / 'canonical_lpi_v3' / 'before.json'
    if not pending and not pending_jobs:
        # A crash after DB commit can only leave a stale examination manifest.
        if (exam.workflow or {}).get('storage_migration', {}).get('contract') == CONTRACT_VERSION:
            write_manifest(db, exam)
            write_json(backup.with_name('completed.json'), {**info, 'manifest_reconciled': True})
            info['manifest_reconciled'] = True
        return info
    if not backup.exists():
        write_json(backup, {'created_at': now().isoformat(), 'examination_id': exam.id,
            'workflow': exam.workflow,
            'series': [{'id': r.id, 'nifti_path': r.nifti_path, 'conversion_status': r.conversion_status} for r in planned],
            'jobs': [{'id': j.id, 'output_path': j.output_path, 'input_snapshot': j.input_snapshot, 'result': j.result} for j in jobs]})
        if (root / 'manifest.json').is_file():
            _copy_immutable(root / 'manifest.json', backup.with_name('original-examination-manifest.json'))
    prepared = {row.id: _prepare_series(row) for row in planned}
    _validate_lineage(db, jobs, prepared)
    migrated_jobs = [(job, *_prepare_job(job, prepared)) for job in pending_jobs]
    try:
        for row in pending:
            row.nifti_path = prepared[row.id]['relative']
        for job, snapshot, result, output in migrated_jobs:
            job.input_snapshot, job.result = snapshot, result
            job.output_path = storage.relative_path(job.volume_id, output)
        exam.workflow = {**(exam.workflow or {}), 'storage_migration': {
            'contract': CONTRACT_VERSION, 'published_at': now().isoformat()}}
        db.flush()
        db.commit()  # All pointers switch together; old manifests have not changed.
    except BaseException:
        db.rollback()
        raise
    info.update(applied=True, converted=len(pending), migrated_jobs=len(migrated_jobs))
    try:
        write_manifest(db, exam)
        write_json(backup.with_name('completed.json'), info)
    except Exception as error:
        # DB publication succeeded; never pretend it was rolled back. A retry
        # rebuilds this derived manifest from the committed database.
        info.update(manifest_repair_required=True, manifest_error=str(error))
    return info


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--examination-id', type=int)
    args = parser.parse_args()
    from app.core.config import Settings
    from app.core.database import create_database
    _, factory = create_database(Settings.from_env().database_url)
    with factory() as db:
        ids = [args.examination_id] if args.examination_id else list(db.scalars(select(Examination.id)))
    for eid in ids:
        with factory() as db:
            print(json.dumps(migrate_examination(db, eid, apply=args.apply), ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
