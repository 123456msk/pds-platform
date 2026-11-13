"""Backfill patient-Z slice-order metadata without rewriting images or results.

Default: inspect only. Run --apply with API/workers stopped for maintenance.
Noncanonical inputs must first use migrate_canonical. Existing task snapshots,
image bytes, original files and mask files remain unchanged.
"""
from copy import deepcopy
from uuid import uuid4
import argparse
import hashlib
import json

from sqlalchemy import func, select

from app.core import storage
from app.models import AnalysisJob, Examination, ImagingSeries, ImagingStudy, ImportJob, now
from app.modules.analysis.artifacts import sha256
from .spatial import describe_path
from .storage import model_input_metadata_path


def _json_bytes(value):
    return json.dumps(value, ensure_ascii=False, indent=2).encode('utf-8')


def _result_images(job):
    root = storage.absolute_path(job.volume_id, job.output_path).resolve()
    items = ([job.result['segmentation']] if job.result.get('segmentation') else []) + list(job.result.get('alignment') or [])
    for item in items:
        image = (root / item['image']).resolve()
        if not image.is_relative_to(root):
            raise ValueError('历史结果路径超出所属任务目录')
        reference = describe_path(image)
        for relative in item.get('masks', {}).values():
            mask = (root / relative).resolve()
            if not mask.is_relative_to(root) or describe_path(mask)['grid_id'] != reference['grid_id']:
                raise ValueError('历史 mask 与其影像网格不一致，请先处理空间迁移')
        yield len(item.get('masks', {}))


def refresh_examination(db, examination_id: int, *, apply=False):
    statement = select(Examination).where(Examination.id == examination_id)
    exam = db.scalar(statement.with_for_update() if apply else statement)
    if exam is None:
        raise ValueError('检查不存在')
    for model, statuses in [(AnalysisJob, ['queued', 'running']),
                            (ImportJob, ['uploading', 'queued', 'parsing', 'converting'])]:
        if db.scalar(select(func.count()).select_from(model).where(model.examination_id == exam.id, model.status.in_(statuses))):
            raise ValueError('检查有运行中任务，请等待结束后再整理层序信息')
    rows = list(db.scalars(select(ImagingSeries).join(ImagingStudy).where(ImagingStudy.examination_id == exam.id)))
    changes, prepared, orders = [], {}, []
    for row in rows:
        if row.conversion_status != 'ready' or not row.nifti_path:
            continue
        image = storage.absolute_path(row.volume_id, row.nifti_path)
        sidecar = model_input_metadata_path(image)
        old = sidecar.read_bytes()
        metadata = json.loads(old)
        geometry = describe_path(image, metadata.get('reference_id', ''))
        geometry['frame_of_reference_uid'] = metadata.get('frame_of_reference_uid', '')
        order = geometry['head_to_foot']
        if (not geometry['spatial_verified'] or geometry['canonical_orientation'] != 'LPI'
                or order['axis'] != 2 or order['reverse']):
            raise ValueError('影像尚未按真实空间统一头脚层序，请先运行 migrate_canonical')
        expected = metadata.get('standardization', {}).get('output_sha256')
        if not expected or sha256(image) != expected:
            raise ValueError('标准影像内容与转换记录不一致，未修改元数据')
        updated = deepcopy(metadata)
        updated['geometry'] = geometry
        updated['standardization']['head_to_foot'] = order
        prepared[row.id] = updated
        orders.append({'series_id': row.id, 'head_to_foot': order, 'grid_id': geometry['grid_id']})
        if updated != metadata:
            changes.append((sidecar, old, _json_bytes(updated)))
    jobs = list(db.scalars(select(AnalysisJob).where(AnalysisJob.examination_id == exam.id, AnalysisJob.status == 'succeeded')))
    masks_checked = sum(count for job in jobs for count in _result_images(job))
    root = storage.exam_dir('v01', exam.patient_id, exam.id, exam.exam_date)
    manifest = root / 'manifest.json'
    if manifest.is_file():
        old = manifest.read_bytes()
        current = json.loads(old)
        updated = deepcopy(current)
        for item in updated.get('series', []):
            if item['id'] in prepared:
                item['model_input_metadata'] = prepared[item['id']]
        if updated != current:
            changes.append((manifest, old, _json_bytes(updated)))
    result = {'examination_id': exam.id, 'series_checked': len(orders), 'masks_checked': masks_checked,
              'metadata_files_to_update': len(changes), 'orders': orders, 'applied': False}
    if not apply or not changes:
        return result
    backup = root / 'maintenance' / 'head_to_foot_v1' / (now().strftime('%Y%m%dT%H%M%S') + '-' + uuid4().hex[:8])
    backup.mkdir(parents=True)
    records = []
    for index, (target, old, _) in enumerate(changes):
        (backup / f'{index:04d}.json').write_bytes(old)
        records.append({'path': str(target), 'backup': f'{index:04d}.json', 'sha256': hashlib.sha256(old).hexdigest()})
    (backup / 'index.json').write_bytes(_json_bytes({'created_at': now().isoformat(), 'files': records}))
    staged, published = [], []
    try:
        for target, old, new in changes:
            temporary = target.with_name(f'.head-to-foot-{uuid4().hex}.tmp')
            staged.append(temporary)
            temporary.write_bytes(new)
        for (target, old, _), temporary in zip(changes, staged):
            if target.read_bytes() != old:
                raise ValueError('影像元数据在整理期间发生变化，请重试')
            temporary.replace(target)
            published.append((target, old))
        db.commit()
    except BaseException:
        db.rollback()
        for target, old in reversed(published):
            temporary = target.with_name(f'.head-to-foot-{uuid4().hex}.tmp')
            temporary.write_bytes(old)
            temporary.replace(target)
        raise
    finally:
        for temporary in staged:
            temporary.unlink(missing_ok=True)
    result.update(applied=True, backup_directory=str(backup))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--examination-id', type=int)
    args = parser.parse_args()
    from app.core.config import Settings
    from app.core.database import create_database
    engine, factory = create_database(Settings.from_env().database_url)
    try:
        with factory() as db:
            ids = [args.examination_id] if args.examination_id else list(db.scalars(select(Examination.id)))
        for eid in ids:
            with factory() as db:
                print(json.dumps(refresh_examination(db, eid, apply=args.apply), ensure_ascii=False), flush=True)
    finally:
        engine.dispose()


if __name__ == '__main__':
    main()
