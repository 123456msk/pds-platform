"""Versioned PET heatmaps within the T2WI prostate mask; historical targets remain readable."""
from copy import deepcopy
from datetime import datetime, timedelta
import io
import json
from pathlib import Path
import shutil
import tempfile
from time import perf_counter
from typing import Literal
from uuid import uuid4

import nibabel as nib
import numpy as np
import SimpleITK as sitk
from PIL import Image
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from nibabel.filebasedimages import ImageFileError
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.celery_app import celery
from app.core import storage, task_runtime
from app.core.security import audit, db_session, require_roles
from app.models import AnalysisJob, Examination, now
from .artifacts import cached_sha256, sha256
from .contracts import FILE_PREFIX
from .geometry import same_grid, spatial_image
from .pet_heatmap import map_heatmap, palette_rgb, render_heatmap_slice
from .heatmap_targets import locate_targets, render_target_markers, TARGET_METHOD, TARGET_PARAMETERS
from .regional_pet_reader import load_regional_volume

router = APIRouter(tags=['PSMA摄取热力图'])
clinical = require_roles('doctor', 'admin')
NOTICE = '颜色表示 PET 摄取强弱。热力图叠加在 T2WI 前列腺轮廓内，供医生阅片参考。'


def source_job(db, exam, chain=None, *, load_inputs=False):
    from .workflow import current_jobs
    job = (chain if chain is not None else current_jobs(db, exam, summaries=True)[0]).get('alignment')
    if not job or job.status != 'succeeded':
        return None
    return db.get(AnalysisJob, job.id) if load_inputs else job


def _exam(db, eid, lock=False):
    statement = select(Examination).where(Examination.id == eid)
    if lock:
        statement = statement.with_for_update().execution_options(populate_existing=True)
    exam = db.scalar(statement)
    if exam is None:
        raise HTTPException(404, '检查不存在')
    return exam


def _inside(root, relative):
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise ValueError('热点输入文件不存在或路径无效')
    return path


def _root(job):
    return storage.absolute_path(job.volume_id, job.output_path)


def _mask_revision(job):
    return (job.result.get('revision') or {}).get('id', '')


def matches_alignment(value, job):
    return bool(job and job.result.get('pet_alignment_status', 'aligned') == 'aligned'
        and value.get('source_job_id') == job.id and value.get('source_mask_revision', '') == _mask_revision(job))


def _current_result(exam, job, require_confirmed=False):
    value = (exam.workflow or {}).get('hotspots') or {}
    if not matches_alignment(value, job):
        return None
    if value.get('status') != 'succeeded' or (require_confirmed and not value.get('confirmed_at')):
        return None
    return deepcopy(value)


def result_current(db, exam, require_confirmed=False, chain=None):
    job = source_job(db, exam, chain) if chain is not None else source_job(db, exam)
    return _current_result(exam, job, require_confirmed)


def public_view(db, exam):
    value = deepcopy((exam.workflow or {}).get('hotspots') or {})
    job = source_job(db, exam)
    current = matches_alignment(value, job)
    if value and not current:
        value = {'status': 'stale', 'source_job_id': value.get('source_job_id'), 'revision': value.get('revision')}
    value.pop('directory', None)
    if current and value.get('status') == 'succeeded' and value.get('display_mode') == 'heatmap':
        if value.get('stage') == '等待医生核对':
            value['stage'] = '热力图已生成'
        value.setdefault('targets_status', 'ready' if 'targets' in value else 'pending')
        if value['targets_status'] in {'pending', 'running'} and value.get('targets_revision') and not targets_lease_active(value):
            value['targets_status'] = 'failed'
            value['targets_error'] = '靶点定位任务未完成，可重试定位；已有热力图保留。'
    value['retry_available'] = current and value.get('status') in {'queued', 'running'} and not lease_active(value)
    return {'status': 'not_started', 'candidates': [], **value, 'notice': NOTICE,
        'can_generate': bool(job and job.result.get('pet_alignment_status', 'aligned') == 'aligned'
                             and not (exam.workflow or {}).get('archived_report_id')),
        'alignment_job_id': job.id if job else None}


def lease_active(value):
    try:
        return datetime.fromisoformat(value.get('lease_until', '')) > now()
    except (ValueError, TypeError):
        return False


class Generate(BaseModel):
    source_job_id: int
    force: bool = False


class CandidateReview(BaseModel):
    id: str = Field(max_length=20)
    included: bool = True
    suspicion: Literal['unassessed', 'low', 'intermediate', 'high'] = 'unassessed'


class Review(BaseModel):
    revision: str = Field(max_length=64)
    review_revision: str | None = Field(default=None, max_length=64)
    source_job_id: int
    registration_checked: bool
    candidates: list[CandidateReview] = Field(max_length=30)


@router.get('/examinations/{eid}/hotspots')
def get_hotspots(eid: int, user=Depends(clinical), db=Depends(db_session)):
    return public_view(db, _exam(db, eid))


@router.post('/examinations/{eid}/hotspots', status_code=202)
def generate_hotspots(eid: int, payload: Generate, request: Request, user=Depends(clinical), db=Depends(db_session)):
    return queue_heatmap(eid, payload, user, db, request=request)


def queue_heatmap(eid, payload, user, db, *, request=None, flow_id=None):
    exam = _exam(db, eid, True)
    from .service import ensure_analysis_idle
    ensure_analysis_idle(db, eid, flow_id=flow_id, allow_prediction=True)
    if (exam.workflow or {}).get('archived_report_id'):
        raise HTTPException(409, '请先取消归档')
    job = source_job(db, exam)
    if not job or job.id != payload.source_job_id:
        raise HTTPException(409, '请先完成对齐并使用当前结果')
    if job.result.get('pet_alignment_status', 'aligned') != 'aligned':
        raise HTTPException(409, job.result.get('pet_alignment_reason') or '当前对齐结果缺少 PET 掩膜')
    existing = (exam.workflow or {}).get('hotspots') or {}
    matches_current = matches_alignment(existing, job)
    if (not payload.force and matches_current
            and existing.get('status') == 'succeeded' and existing.get('display_mode') == 'heatmap'):
        return public_view(db, exam)
    if matches_current and existing.get('status') in {'queued', 'running'}:
        # A worker can be interrupted on restart. Permit explicit retry after the
        # existing job's lease expires rather than leaving a permanent busy state.
        if lease_active(existing):
            return public_view(db, exam)
    token = uuid4().hex
    exam.workflow = {**(exam.workflow or {}), 'hotspots': {'revision': token, 'source_job_id': job.id,
        'source_mask_revision': _mask_revision(job),
        'status': 'queued', 'stage': '等待生成热力图', 'parameters': {}, 'display_mode': 'heatmap',
        'created_at': now().isoformat(), 'lease_until': (now() + timedelta(minutes=10)).isoformat(),
        'created_by': user.id, 'candidates': []}}
    if flow_id:
        flow = exam.workflow['one_click']
        exam.workflow = {**exam.workflow, 'one_click': {**flow, 'heatmap_revision': token}}
    if request:
        audit(db, request, user, '生成PSMA摄取热力图', exam.exam_number, f'对齐结果 {job.id}')
    db.commit()
    try:
        run_hotspots.apply_async(args=[eid, token], queue='analysis')
    except Exception:
        exam = _exam(db, eid, True)
        data = dict(exam.workflow.get('hotspots', {}))
        if data.get('revision') == token:
            data.update(status='failed', error='任务队列不可用，请稍后重试')
            exam.workflow = {**exam.workflow, 'hotspots': data}; db.commit()
        raise HTTPException(503, '热点任务未能入队') from None
    return public_view(db, exam)


class LocateTargets(BaseModel):
    revision: str = Field(max_length=64)


def targets_lease_active(value):
    try:
        return datetime.fromisoformat(value.get('targets_lease_until', '')) > now()
    except (ValueError, TypeError):
        return False


def target_directory(job, value):
    directory = storage.absolute_path(job.volume_id, value['directory']).resolve()
    if not directory.is_relative_to(_root(job).resolve()):
        raise ValueError('热力图文件路径无效')
    return directory


@router.post('/examinations/{eid}/hotspots/targets', status_code=202)
def prepare_targets(eid: int, payload: LocateTargets, request: Request, user=Depends(clinical), db=Depends(db_session)):
    return queue_targets(eid, payload, user, db, request=request)


def queue_targets(eid, payload, user, db, *, request=None, flow_id=None):
    exam = _exam(db, eid, True)
    value = result_current(db, exam)
    if not value or value.get('display_mode') != 'heatmap' or value.get('revision') != payload.revision:
        raise HTTPException(409, '热力图已更新，请重新加载')
    if 'targets' in value and value.get('targets_status', 'ready') == 'ready':
        return public_view(db, exam)
    from .service import ensure_analysis_idle
    ensure_analysis_idle(db, eid, flow_id=flow_id, allow_prediction=True)
    if (exam.workflow or {}).get('archived_report_id'):
        raise HTTPException(409, '检查已归档，不能修改定位结果')
    if value.get('targets_status') in {'pending', 'running'} and targets_lease_active(value):
        return public_view(db, exam)
    token = uuid4().hex
    value.update(targets_status='pending', targets_revision=token, targets_error=None,
                 targets_lease_until=(now() + timedelta(minutes=10)).isoformat())
    exam.workflow = {**exam.workflow, 'hotspots': value}
    if flow_id:
        flow = exam.workflow['one_click']
        exam.workflow = {**exam.workflow, 'one_click': {**flow, 'targets_revision': token}}
    if request:
        audit(db, request, user, '定位热力图靶点', exam.exam_number, '复用已有热力图，不重新运行模型')
    db.commit()
    try:
        run_targets.apply_async(args=[eid, payload.revision, token], queue='analysis')
    except Exception:
        exam = _exam(db, eid, True)
        current = dict((exam.workflow or {}).get('hotspots') or {})
        if current.get('revision') == payload.revision and current.get('targets_revision') == token:
            current.update(targets_status='failed', targets_error='定位任务队列不可用，请重试')
            exam.workflow = {**exam.workflow, 'hotspots': current}; db.commit()
        raise HTTPException(503, '靶点定位未能入队，已有热力图保留') from None
    return public_view(db, exam)


@celery.task(name='pds.locate_heatmap_targets')
def run_targets(eid, revision, token):
    with task_runtime.session() as db:
        exam = _exam(db, eid, True)
        value = result_current(db, exam)
        if (not value or value.get('revision') != revision or value.get('targets_revision') != token
                or value.get('targets_status') not in {'pending', 'running'}):
            return
        job = source_job(db, exam, load_inputs=True)
        value.update(targets_status='running')
        exam.workflow = {**exam.workflow, 'hotspots': value}; db.commit()
        try:
            directory = target_directory(job, value)
            # Reuse the saved continuous volume; neither PET registration nor any
            # model is rerun, and the heatmap/review revisions stay unchanged.
            started = perf_counter()
            mapped = sitk.ReadImage(str(_inside(directory, 'heatmap.nii')))
            targets = locate_targets(mapped,
                sitk.ReadImage(str(_inside(directory, 'heatmap-support.nii'))), value['mri_to_pet_lps'])
            elapsed = round(perf_counter() - started, 3)
            db.expire_all(); exam = _exam(db, eid, True)
            current = result_current(db, exam)
            if (not current or current.get('revision') != revision or current.get('targets_revision') != token
                    or (exam.workflow or {}).get('archived_report_id')):
                return
            current.update(targets=targets, targets_status='ready', targets_error=None,
                           targets_method=TARGET_METHOD, targets_parameters=TARGET_PARAMETERS,
                           targets_elapsed_seconds=elapsed,
                           targets_finished_at=now().isoformat(), mri_size=list(mapped.GetSize()))
            exam.workflow = {**exam.workflow, 'hotspots': current}; db.commit()
        except Exception as error:
            db.rollback(); exam = _exam(db, eid, True)
            current = result_current(db, exam)
            if current and current.get('revision') == revision and current.get('targets_revision') == token:
                current.update(targets_status='failed', targets_error=str(error)[:300])
                exam.workflow = {**exam.workflow, 'hotspots': current}; db.commit()


def _affine(matrix):
    matrix = np.asarray(matrix, dtype=float)
    if matrix.shape != (4, 4) or not np.isfinite(matrix).all() or not np.allclose(matrix[3], [0, 0, 0, 1]) or abs(np.linalg.det(matrix[:3,:3])) < 1e-8:
        raise ValueError('空间变换无效或不可逆')
    transform = sitk.AffineTransform(3)
    transform.SetMatrix(matrix[:3,:3].ravel().tolist())
    transform.SetTranslation(matrix[:3,3].tolist())
    return transform


def extract_candidates(pet, wg, pz, tz, mri, mri_to_pet, percentile=90, minimum_volume_mm3=20):
    """Quantify in PET space; use MRI->PET only as the resampler pull transform."""
    for mask in [wg, pz, tz]:
        if not same_grid(pet, mask):
            raise ValueError('PET 与前列腺 Mask 空间不一致')
    matrix = np.asarray(mri_to_pet, dtype=float)
    transform = _affine(matrix)
    inverse = np.linalg.inv(matrix)
    pixels = sitk.GetArrayFromImage(pet)
    region = sitk.GetArrayFromImage(wg) > 0
    valid = region & np.isfinite(pixels) & (pixels > 0)
    samples = pixels[valid]
    labels = np.zeros(pixels.shape, dtype=np.uint16)
    candidates = []
    threshold = float(np.percentile(samples, percentile)) if samples.size else None
    if samples.size and float(np.ptp(samples)) > max(abs(float(np.median(samples))), 1) * 1e-6:
        # Quantile ties must not label a uniform background as one giant lesion.
        selected = sitk.GetImageFromArray((valid & (pixels >= threshold) & (pixels > np.median(samples))).astype(np.uint8))
        selected.CopyInformation(pet)
        components = sitk.ConnectedComponent(selected, False)
        component_pixels = sitk.GetArrayFromImage(components)
        statistics = sitk.LabelShapeStatisticsImageFilter(); statistics.Execute(components)
        zones = {'pz': sitk.GetArrayFromImage(pz) > 0, 'tz': sitk.GetArrayFromImage(tz) > 0}
        ordered = []
        for label in statistics.GetLabels():
            if statistics.GetPhysicalSize(label) < minimum_volume_mm3:
                continue
            indices = np.argwhere(component_pixels == label)
            values = pixels[tuple(indices.T)]
            ordered.append((float(values.max()), label, indices, values))
        for number, (peak, label, indices, values) in enumerate(sorted(ordered, key=lambda x: (-x[0], x[1]))[:30], 1):
            peak_zyx = indices[int(np.argmax(values))]
            pet_point = np.asarray(pet.TransformIndexToPhysicalPoint(tuple(int(i) for i in peak_zyx[::-1])))
            mri_point = (inverse @ np.r_[pet_point, 1])[:3]
            mri_index = mri.TransformPhysicalPointToContinuousIndex(tuple(mri_point))
            in_view = all(-.5 <= coordinate < size-.5 for coordinate, size in zip(mri_index, mri.GetSize()))
            if not in_view:
                continue
            labels[tuple(indices.T)] = number
            overlap = {key: int(mask[tuple(indices.T)].sum()) for key, mask in zones.items()}
            zone = max(overlap, key=overlap.get) if max(overlap.values()) else 'wg'
            candidates.append({'id': f'L{number:02d}', 'label': number,
                'zone': zone, 'volume_mm3': round(statistics.GetPhysicalSize(label), 2),
                'peak_value': peak, 'mean_value': float(values.mean()),
                'peak_percentile': round(float(np.count_nonzero(samples <= peak) / len(samples) * 100), 1),
                'pet_lps_mm': pet_point.tolist(), 'target_lps_mm': mri_point.tolist(),
                'mri_index': list(mri_index), 'slice': int(np.clip(round(mri_index[2]), 0, mri.GetSize()[2]-1)),
                'included': True, 'suspicion': 'unassessed'})
    label_image = sitk.GetImageFromArray(labels); label_image.CopyInformation(pet)
    mapped = sitk.Resample(label_image, mri, transform, sitk.sitkNearestNeighbor, 0, sitk.sitkUInt16)
    return candidates, mapped, threshold


def _compute(job, directory, parameters):
    started = perf_counter()
    root = _root(job)
    items = {item['kind']: item for item in job.result.get('alignment', [])}
    if not {'pet', 't2w'}.issubset(items):
        raise ValueError('对齐结果缺少 PET 或 T2WI')
    if not items['t2w'].get('masks', {}).get('wg') or not items['pet'].get('masks', {}).get('wg'):
        raise ValueError('对齐结果缺少 MRI 或 PET 的前列腺 Mask')
    transform_manifest = next((entry['path'] for entry in job.result.get('artifacts', [])
        if entry['path'].endswith('transforms/manifest.json')), None)
    if transform_manifest is None:
        transform_manifest = next((candidate for candidate in (
            'alignment/results/transforms/manifest.json', 'alignment/transforms/manifest.json')
            if (root / candidate).is_file()), 'alignment/transforms/manifest.json')
    paths = [items['pet']['image'], items['t2w']['image'], items['pet']['masks']['wg'],
             items['t2w']['masks']['wg'], transform_manifest]
    hashes = {entry['path']: entry['sha256'] for entry in job.result.get('artifacts', [])}
    for relative in paths:
        if not hashes.get(relative) or sha256(_inside(root, relative)) != hashes[relative]:
            raise ValueError('对齐产物已变化，请重新保存掩膜或执行对齐')
    transforms = json.loads(_inside(root, paths[-1]).read_text(encoding='utf-8'))
    matrix = np.asarray(transforms['ct_to_pet_lps']) @ np.asarray(transforms['mri_to_ct_lps'])
    validated = perf_counter()
    pet_path = _inside(root, items['pet']['image'])
    pet_shape = nib.load(pet_path).shape
    if len(pet_shape) != 3 and not (len(pet_shape) == 4 and pet_shape[3] == 1):
        raise ValueError('热力图仅支持单个 PET 三维体积，请先明确选择 PET 时相')
    # Preserve the faster sequential ITK decode for standard 3D volumes.
    pet = spatial_image(pet_path) if len(pet_shape) == 4 else sitk.ReadImage(str(pet_path))
    mri_path = _inside(root, items['t2w']['image'])
    mri = spatial_image(mri_path) if len(nib.load(mri_path).shape) == 4 else sitk.ReadImage(str(mri_path))
    pet_mask = sitk.ReadImage(str(_inside(root, items['pet']['masks']['wg'])))
    mri_mask = sitk.ReadImage(str(_inside(root, items['t2w']['masks']['wg'])))
    loaded = perf_counter()
    mapped, support, metadata = map_heatmap(pet, pet_mask, mri, mri_mask, matrix)
    mapped_at = perf_counter()
    del pet, pet_mask
    targets = locate_targets(mapped, support, matrix)
    located = perf_counter()
    directory.mkdir(parents=True, exist_ok=False)
    sitk.WriteImage(mapped, str(directory / 'heatmap.nii'))
    sitk.WriteImage(support, str(directory / 'heatmap-support.nii'))
    sitk.WriteImage(sitk.Cast(mri_mask > 0, sitk.sitkUInt8), str(directory / 'mask.nii'))
    # One server-side decode; the browser only receives the requested PNG plane.
    sitk.WriteImage(mri, str(directory / 't2w.nii'))
    pixels = sitk.GetArrayViewFromImage(mri)
    values = pixels[np.isfinite(pixels)]
    window = np.percentile(values, [1, 99]).tolist() if values.size else [0, 1]
    unit = (job.input_snapshot.get('series', {}).get('pet', {}).get('model_input_metadata', {}).get('intensity') or {}).get('space', 'unknown')
    timings = {'verify_artifacts': round(validated - started, 3), 'read_volumes': round(loaded - validated, 3),
        'map_heatmap': round(mapped_at - loaded, 3), 'locate_targets': round(located - mapped_at, 3),
        'prepare_viewer': round(perf_counter() - located, 3)}
    return {'candidates': [], 'display_mode': 'heatmap', **metadata, 'intensity_space': unit,
        'targets': targets, 'targets_status': 'ready', 'targets_revision': uuid4().hex,
        'targets_method': TARGET_METHOD, 'targets_parameters': TARGET_PARAMETERS,
        'targets_elapsed_seconds': timings['locate_targets'], 'timings_seconds': timings,
        'coordinate_system': 'LPS / mm', 'slices': mri.GetSize()[2], 'mri_size': list(mri.GetSize()),
        'window': window, 'spacing': list(mri.GetSpacing()), 'mri_to_pet_lps': matrix.tolist(),
        'manual_mask_revision': any(bool(items[kind].get('metadata', {}).get('manual_revision')) for kind in ['pet', 't2w']),
        'source_hashes': {key: hashes[key] for key in paths}, 'algorithm': 'masked-pet-to-t2w-heatmap-v1',
        'notice': NOTICE}


@celery.task(name='pds.generate_hotspots')
def run_hotspots(eid, token):
    started = perf_counter()
    with task_runtime.session() as db:
        exam = _exam(db, eid, True)
        value = dict((exam.workflow or {}).get('hotspots', {}))
        job = source_job(db, exam, load_inputs=True)
        if (value.get('revision') != token or value.get('status') not in {'queued', 'running'}
                or not matches_alignment(value, job)):
            return
        value.update(status='running', stage='将 PET 摄取分布映射到 T2WI Mask', started_at=now().isoformat())
        exam.workflow = {**exam.workflow, 'hotspots': value}; db.commit()
        try:
            directory = _root(job) / '.hotspots' / token
            with tempfile.TemporaryDirectory(prefix='pds-hotspots-') as temporary:
                pending = Path(temporary) / 'result'
                result = _compute(job, pending, value['parameters'])
                db.expire_all()
                exam = _exam(db, eid, True)
                current = dict(exam.workflow.get('hotspots', {}))
                latest = source_job(db, exam)
                if current.get('revision') != token or not matches_alignment(current, latest):
                    return  # Upstream deletion/edit invalidated the run.
                # Publish while holding the same examination lock as deletion;
                # a canceled run must never recreate a deleted analysis tree.
                directory.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(pending, directory)
                current.update(result, status='succeeded', stage='热力图已生成', elapsed_seconds=round(perf_counter()-started, 2),
                    directory=storage.relative_path(job.volume_id, directory), finished_at=now().isoformat())
                exam.workflow = {**exam.workflow, 'hotspots': current}; db.commit()
        except Exception as error:
            db.rollback(); exam = _exam(db, eid, True)
            current = dict(exam.workflow.get('hotspots', {}))
            if current.get('revision') == token:
                current.update(status='failed', error=str(error)[:300], elapsed_seconds=round(perf_counter()-started, 2))
                exam.workflow = {**exam.workflow, 'hotspots': current}; db.commit()


@router.post('/examinations/{eid}/hotspots/confirm')
def confirm_hotspots(eid: int, payload: Review, request: Request, user=Depends(clinical), db=Depends(db_session)):
    exam = _exam(db, eid, True)
    from .service import ensure_analysis_idle
    ensure_analysis_idle(db, eid)
    value = result_current(db, exam)
    if (exam.workflow or {}).get('archived_report_id') or not value or value['revision'] != payload.revision or value['source_job_id'] != payload.source_job_id:
        raise HTTPException(409, '热点结果已更新或检查已归档，请重新加载')
    if payload.review_revision != value.get('review_revision'):
        raise HTTPException(409, '热点核对结果已被更新，请重新加载后再保存')
    if not payload.registration_checked:
        raise HTTPException(422, '请先核对 PET 热点在 T2WI 上的位置')
    updates = {entry.id: entry for entry in payload.candidates}
    if len(updates) != len(payload.candidates) or set(updates) != {entry['id'] for entry in value['candidates']}:
        raise HTTPException(422, '热点列表与当前结果不一致')
    if value.get('confirmed_at') and all(
            entry.get('included') == updates[entry['id']].included and entry.get('suspicion') == updates[entry['id']].suspicion
            for entry in value['candidates']):
        return public_view(db, exam)
    for entry in value['candidates']:
        entry.update(updates[entry['id']].model_dump(exclude={'id'}))
    # Confirmation is versioned independently of the generated files.
    value.update(confirmed_at=now().isoformat(), confirmed_by=user.id, review_revision=uuid4().hex,
                 registration_checked=True, stage='已核对')
    exam.workflow = {**exam.workflow, 'hotspots': value}
    if value.get('display_mode') == 'heatmap':
        audit(db, request, user, '确认PSMA摄取热力图', exam.exam_number, '已核对 PET → T2WI Mask 叠加位置')
    else:
        audit(db, request, user, '确认PSMA热点', exam.exam_number, f"纳入 {sum(c['included'] for c in value['candidates'])} 个候选")
    db.commit()
    return public_view(db, exam)


def _original_regional_source(job, root, kind, artifacts):
    """Resolve the immutable, uncropped input of this analysis, never a newer series."""
    snapshot = ((getattr(job, 'input_snapshot', None) or {}).get('series') or {}).get(kind) or {}
    for relative in (f'input/{FILE_PREFIX[kind]}.nii.gz', f'inputs/{kind}.nii.gz'):
        digest = snapshot.get('sha256') or artifacts.get(relative)
        if not digest:
            continue
        try:
            copied = _inside(root, relative)
            if cached_sha256(copied) == digest:
                return copied, digest
        except (OSError, ValueError):
            pass
    if snapshot.get('volume_id') and snapshot.get('nifti_path'):
        try:
            original = storage.absolute_path(snapshot['volume_id'], snapshot['nifti_path'])
            if original.is_file() and cached_sha256(original) == digest:
                return original, digest
        except (OSError, ValueError, storage.StorageError):
            pass
    return None, None


def _regional_volume(eid, revision, db):
    exam = _exam(db, eid)
    job = source_job(db, exam, load_inputs=True)
    value = _current_result(exam, job)
    if not value or value.get('display_mode') != 'heatmap' or value.get('revision') != revision:
        raise HTTPException(409, '热力图已更新，请重新加载')
    try:
        root = _root(job)
        directory = target_directory(job, value)
        paths = tuple(_inside(directory, name) for name in ('t2w.nii', 'mask.nii', 'heatmap.nii', 'heatmap-support.nii'))
        artifacts = {item['path']: item.get('sha256') for item in job.result.get('artifacts', [])}
        mri_path, mri_digest = _original_regional_source(job, root, 't2w', artifacts)
        pet_path, pet_digest = _original_regional_source(job, root, 'pet', artifacts)
        pet_item = next((item for item in job.result.get('alignment', []) if item.get('kind') == 'pet'), {})
        relative = (pet_item.get('masks') or {}).get('wg')
        mask_digest = (value.get('source_hashes') or {}).get(relative)
        mask_path = None
        if relative and mask_digest and artifacts.get(relative) == mask_digest:
            try:
                mask_path = _inside(root, relative)
            except ValueError:
                pass  # The original images remain readable when the optional PET contour is missing.
        return load_regional_volume(paths, value, pet_path, pet_digest,
                                    mri_path=mri_path, mri_digest=mri_digest, pet_full_fov=pet_path is not None,
                                    pet_mask_path=mask_path, pet_mask_digest=mask_digest)
    except (ImageFileError, OSError, RuntimeError, ValueError):
        raise HTTPException(409, '当前热力图的区域影像不可读取，请刷新后重试') from None


@router.get('/examinations/{eid}/hotspots/regional')
def regional_metadata(eid: int, revision: str = Query(..., max_length=64), user=Depends(clinical), db=Depends(db_session),
                      defer_range: bool = False):
    volume = _regional_volume(eid, revision, db)
    metadata = volume.metadata
    if not defer_range and metadata.get('native_pet') is not None:
        # Clients that predate deferred range loading still receive the full range.
        try:
            full_range = volume.pet_full_range()
        except (ImageFileError, OSError, RuntimeError, ValueError, HTTPException):
            metadata = {**metadata, 'native_pet': None, 'pet_full_fov': False, 'pet_context': False}
            metadata['local_volumes'] = {role: value for role, value in metadata['local_volumes'].items()
                                         if role not in {'pet', 'pet-mask'}}
        else:
            metadata = {**metadata, 'native_pet': {**metadata['native_pet'], 'range': full_range}}
    return JSONResponse(metadata, headers={'Cache-Control': 'private, no-store'})


@router.get('/examinations/{eid}/hotspots/regional/pet-range')
def regional_pet_range(eid: int, revision: str = Query(..., max_length=64), user=Depends(clinical), db=Depends(db_session)):
    volume = _regional_volume(eid, revision, db)
    try:
        full_range = volume.pet_full_range()
    except (ImageFileError, OSError, RuntimeError, ValueError) as error:
        raise HTTPException(422, '原始 PET 摄取范围不可读取，请重试') from error
    if full_range is None:
        raise HTTPException(422, '未找到本次分析对应的完整原始 PET')
    return JSONResponse({'range': full_range}, headers={'Cache-Control': 'private, no-store'})


@router.get('/examinations/{eid}/hotspots/regional/volumes/{role}')
def regional_file(eid: int, role: str, revision: str = Query(..., max_length=64), user=Depends(clinical), db=Depends(db_session),
                  version: str | None = None):
    volume = _regional_volume(eid, revision, db)
    path = (volume.files or {}).get(role)
    if path is None:
        raise HTTPException(404, '缺少本次分析对应的影像')
    if version is not None and version != volume.metadata['local_volumes'].get(role):
        raise HTTPException(409, '影像缓存版本已变化，请重新打开')
    return FileResponse(path, media_type='application/octet-stream', headers={'Cache-Control': 'private, no-store'})


@router.get('/examinations/{eid}/hotspots/regional/{index}')
def regional_plane(eid: int, index: int, revision: str = Query(..., max_length=64), user=Depends(clinical), db=Depends(db_session)):
    """Four row-major planes on one grid: float64 LE MRI/PET, uint8 mask/support."""
    volume = _regional_volume(eid, revision, db)
    try:
        payload = volume.mri_plane(index)
    except (ImageFileError, OSError, RuntimeError, ValueError):
        raise HTTPException(409, '当前 MRI 切片不可读取，请刷新后重试') from None
    if payload is None:
        raise HTTPException(422, 'MRI 层号超出影像范围')
    return Response(payload, media_type='application/octet-stream', headers={'Cache-Control': 'private, no-store'})


@router.get('/examinations/{eid}/hotspots/regional/pet/{index}')
def regional_pet_plane(eid: int, index: int, revision: str = Query(..., max_length=64), user=Depends(clinical), db=Depends(db_session), contour: bool = False):
    """The original, uncropped native grid PET plane as row-major float64 LE."""
    volume = _regional_volume(eid, revision, db)
    if volume.metadata['native_pet'] is None:
        raise HTTPException(422, '未找到本次分析对应的完整原始 PET')
    try:
        payload = volume.pet_plane(index, contour)
    except (ImageFileError, OSError, RuntimeError, ValueError):
        raise HTTPException(422, '当前 PET 切片不可读取，请刷新后重试') from None
    if payload is None:
        raise HTTPException(422, 'PET 层号超出影像范围')
    return Response(payload, media_type='application/octet-stream', headers={'Cache-Control': 'private, no-store'})


@router.get('/examinations/{eid}/hotspots/preview/{index}')
def preview(eid: int, index: int, revision: str = Query(..., max_length=64), opacity: float = Query(.5, ge=0, le=1),
            selected: str = Query('', max_length=20), user=Depends(clinical), db=Depends(db_session),
            heatmap: bool = True, outline: bool = True, level_min: float | None = None, level_max: float | None = None,
            markers: bool = True):
    import nibabel as nib
    exam = _exam(db, eid)
    value = result_current(db, exam)
    if not value or value['revision'] != revision:
        raise HTTPException(409, '热点已失效，请重新提取')
    job = source_job(db, exam, load_inputs=True)
    directory = storage.absolute_path(job.volume_id, value['directory'])
    if not directory.is_relative_to(_root(job).resolve()):
        raise HTTPException(409, '热点文件路径无效')
    image = nib.load(str(_inside(directory, 't2w.nii')), mmap=True)
    if not 0 <= index < image.shape[2]:
        raise HTTPException(422, '层号越界')
    pixels = np.asarray(image.dataobj[:, :, index]).T
    if value.get('display_mode') == 'heatmap':
        levels = list(value['heatmap_range'])
        if level_min is not None:
            levels[0] = level_min
        if level_max is not None:
            levels[1] = level_max
        def plane(name):
            return np.asarray(nib.load(str(_inside(directory, name)), mmap=True).dataobj[:, :, index]).T
        try:
            rgb = render_heatmap_slice(pixels, plane('mask.nii'), plane('heatmap.nii'), plane('heatmap-support.nii'),
                value['window'], levels, opacity, heatmap and not value.get('empty_signal'), outline)
            if markers:
                rgb = render_target_markers(rgb, value.get('targets', []), index, selected)
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
    else:
        # Historical candidate reports retain their original appearance.
        low, high = value['window']; gray = np.clip((np.nan_to_num(pixels)-low)/max(high-low,1e-8),0,1)*255
        rgb = np.repeat(gray[:,:,None],3,axis=2)
        labels = np.asarray(nib.load(str(_inside(directory, 'labels.nii')), mmap=True).dataobj[:,:,index]).T
        palette = {'unassessed': (255,185,65), 'low': (80,190,240), 'intermediate': (255,175,45), 'high': (240,65,85)}
        for candidate in value['candidates']:
            if not candidate.get('included', True):
                continue
            if selected and candidate['id'] != selected:
                continue
            mask = labels == candidate['label']
            rgb[mask] = (1-opacity)*rgb[mask]+opacity*np.asarray(palette[candidate['suspicion']])
    output = Image.fromarray(rgb.astype('uint8'))
    width,height = output.size; spacing = value['spacing']
    if value.get('display_mode') == 'heatmap':
        # Keep the hard mask boundary; RGB interpolation after compositing can
        # otherwise smear heatmap colors onto pixels outside the prostate.
        output = output.resize((width,max(1,round(height*spacing[1]/spacing[0]))), Image.Resampling.NEAREST)
        output.thumbnail((900,900), Image.Resampling.NEAREST)
    else:
        output = output.resize((width,max(1,round(height*spacing[1]/spacing[0])))); output.thumbnail((900,900))
    stream = io.BytesIO(); output.save(stream,format='PNG',optimize=True)
    return Response(stream.getvalue(), media_type='image/png', headers={'Cache-Control':'private, no-store'})
