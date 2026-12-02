"""Authenticated volume catalogue; voxel data stays in existing download APIs."""
from functools import lru_cache
import math
from pathlib import Path
from typing import Annotated, Literal

import nibabel as nib
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from starlette.formparsers import MultiPartException, MultiPartParser

from app.core import storage
from app.core.security import db_session, require_roles
from app.models import AnalysisJob, Examination, ImagingSeries, ImagingStudy, ImportJob, Patient
from app.modules.analysis.contracts import ZONE_LABELS, ZONES
from app.modules.analysis.image_inputs import result_display_intensity
from app.modules.analysis.workflow import current_jobs
from .diffusion import diffusion_b_values
from .mask_extent import display_layer_counts, range_response
from .probe import slice_provenance

MAX_REVISION_BYTES = 200 * 1024 * 1024
MAX_MASK_UPLOAD_BYTES = 4 * 1024 ** 3
MAX_MASK_PATCH_VOXELS = 100_000
MAX_MASK_PATCH_BYTES = 8 * 1024 * 1024


class ReadingRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def limited(request: Request):
            if request.method == 'POST' and request.url.path.endswith('/reading/revisions/files'):
                async def bounded_stream():
                    total = 0
                    async for chunk in request.stream():
                        total += len(chunk)
                        if total > MAX_MASK_UPLOAD_BYTES:
                            raise MultiPartException('掩膜文件总大小超过 4 GiB')
                        yield chunk
                parser = MultiPartParser(request.headers, bounded_stream(), max_files=3, max_fields=7)
                try:
                    form = await parser.parse()
                except MultiPartException as error:
                    raise HTTPException(413, error.message) from error
                request._form = form
                try:
                    return await handler(request)
                finally:
                    await form.close()
            if request.method == 'POST' and request.url.path.endswith(('/reading/revisions', '/reading/revisions/patch')):
                limit = MAX_MASK_PATCH_BYTES if request.url.path.endswith('/patch') else MAX_REVISION_BYTES
                raw_length = request.headers.get('content-length', '')
                if raw_length and (not raw_length.isdigit() or int(raw_length) > limit):
                    raise HTTPException(413, '标注差异数据过大，请分批修改并保存')
                data = bytearray()
                async for chunk in request.stream():
                    if len(data) + len(chunk) > limit:
                        raise HTTPException(413, '标注差异数据过大，请分批修改并保存')
                    data.extend(chunk)
                request._body = bytes(data)
            return await handler(request)
        return limited


router = APIRouter(tags=['阅片工作台'], route_class=ReadingRoute)
clinical = require_roles('doctor', 'admin')
KIND_LABELS = {'t2w': 'T2WI', 'dwi': 'DWI', 'adc': 'ADC', 'ct': 'CT', 'pet': 'PET'}
SERIES_KINDS = {'T2WI': 't2w', 'T2W': 't2w', 'DWI': 'dwi', 'ADC': 'adc', 'CT': 'ct', 'PET': 'pet'}
PHASE_LABELS = {'segmentation': '分割', 'alignment': '对齐', 'prediction': '预测'}


def exam_record(db: Session, examination_id: int, lock=False) -> Examination:
    statement = select(Examination).where(Examination.id == examination_id)
    if lock:
        statement = statement.with_for_update().execution_options(populate_existing=True)
    exam = db.scalar(statement)
    if exam is None:
        raise HTTPException(404, '检查不存在')
    return exam


def result_sources(result: dict) -> list[dict]:
    if result.get('phase') in {'alignment', 'prediction'}:
        return result.get('alignment') or []
    if result.get('phase') == 'segmentation' and result.get('segmentation'):
        return [result[key] for key in ('segmentation', 'ct_segmentation') if result.get(key)]
    return []


def job_sources(job: AnalysisJob) -> list[dict]:
    return result_sources(job.result or {})


def supports_mri_remap(result: dict) -> bool:
    return result.get('phase') == 'alignment' and result.get('alignment_method') == 'centroid_translation'


def result_mask_zones(phase: str, kind: str) -> tuple[str, ...]:
    return ('wg',) if phase == 'segmentation' and kind == 'ct' else ZONES


def artifact_path(job: AnalysisJob, relative: str) -> Path:
    if not job.output_path or not isinstance(relative, str) or not relative:
        raise HTTPException(404, '分析产物不存在')
    try:
        root = storage.absolute_path(job.volume_id, job.output_path).resolve()
        candidate = (root / relative).resolve()
    except (OSError, storage.StorageError):
        raise HTTPException(404, '分析产物路径无效') from None
    if not candidate.is_relative_to(root) or not candidate.is_file():
        raise HTTPException(404, '分析产物不存在')
    return candidate


@lru_cache(maxsize=256)
def _header(path: str, size: int, modified_ns: int) -> dict:
    # nibabel loads the header/proxy here, never the complete voxel array.
    image = nib.load(path)
    shape = list(image.shape)
    if len(shape) not in (3, 4) or any(value < 1 for value in shape):
        raise ValueError('阅片工作台需要非空的 3D 或 4D 影像')
    spacing = [float(value) for value in image.header.get_zooms()[:3]]
    if not all(math.isfinite(value) and value > 0 for value in spacing):
        raise ValueError('影像间距无效')
    from app.modules.imaging.spatial import describe_image
    geometry = describe_image(image)
    return {'shape': shape, 'spacing': geometry['spacing_mm'], 'geometry': geometry, 'volume_count': shape[3] if len(shape) == 4 else 1,
        'byte_size': size, 'decoded_byte_size': math.prod(shape) * image.get_data_dtype().itemsize}


def volume_info(path: Path, url: str) -> dict:
    info = path.stat()
    return {'url': url, 'streamable': True, 'name': path.name, **_header(str(path), info.st_size, info.st_mtime_ns)}


def job_volume_url(examination_id: int, job: AnalysisJob, kind: str, role: str, relative: str) -> str:
    artifact = next((item for item in (job.result or {}).get('artifacts', []) if item.get('path') == relative), None)
    if artifact:
        return f"/api/analysis-jobs/{job.id}/artifacts/{artifact['id']}"
    # Older manifests may omit a file index. Only allow known image/mask roles.
    return f'/api/examinations/{examination_id}/reading/jobs/{job.id}/{kind}/{role}'


@router.get('/examinations/{examination_id}/reading')
def reading_catalogue(examination_id: int, job_id: int | None = Query(None, gt=0),
    series_ids: str | None = Query(None, max_length=2048), kinds: str | None = Query(None, max_length=100),
    user=Depends(clinical), db: Session = Depends(db_session)):
    exam = exam_record(db, examination_id)
    patient = db.get(Patient, exam.patient_id)
    selected_ids = None
    if series_ids is not None:
        parts = series_ids.split(',')
        if not parts or len(parts) > 100 or any(not part.isascii() or not part.isdigit() or int(part) <= 0 for part in parts):
            raise HTTPException(422, '请选择有效的影像序列')
        selected_ids = {int(part) for part in parts}
    selected_kinds = set(kinds.split(',')) if kinds is not None else None
    if selected_kinds is not None and (not selected_kinds or not selected_kinds <= set(KIND_LABELS)):
        raise HTTPException(422, '请选择有效的结果模态')
    originals_only = selected_ids is not None and job_id is None
    chain, history = ({}, []) if originals_only else current_jobs(db, exam)
    if job_id is not None and not any(job.id == job_id for job in history):
        raise HTTPException(404, '分析任务不存在或不属于本次检查')
    current_ids = {job.id for job in chain.values()}
    active = any(job.status in {'queued', 'running'} for job in history)
    importing = bool(history) and bool(db.scalar(select(func.count()).select_from(ImportJob).where(
        ImportJob.examination_id == examination_id, ImportJob.status.in_(['uploading', 'queued', 'parsing']))))
    sources, warnings = [], []
    series = db.scalars(select(ImagingSeries).join(ImagingStudy).where(
        ImagingStudy.examination_id == examination_id).order_by(ImagingSeries.id)).all()
    original_series = {row.id: row for row in series}
    source_metadata = {}

    def metadata_for(row):
        if row.id not in source_metadata:
            from app.modules.imaging.storage import model_input_metadata
            source_metadata[row.id] = model_input_metadata(row)
        return source_metadata[row.id]

    def provenance_for(image, row):
        archive = storage.absolute_path(row.volume_id, row.relative_path) if row.file_format == 'dicom' and row.relative_path else None
        return slice_provenance(image, metadata_for(row), archive)
    if selected_ids is not None and not selected_ids <= {row.id for row in series}:
        raise HTTPException(404, '所选序列不存在或不属于本次检查')
    # A result opens only that result; an explicit series selection opens only those images.
    series = [row for row in series if row.id in selected_ids] if selected_ids is not None else ([] if job_id is not None else series)
    for row in series:
        if row.conversion_status != 'ready' or not row.nifti_path:
            warnings.append(f'{row.series_type} 序列 {row.id} 尚无可用三维影像')
            continue
        try:
            path = storage.absolute_path(row.volume_id, row.nifti_path)
            from app.modules.imaging.standardization import file_version
            image = volume_info(path, f'/api/examinations/{examination_id}/imaging/series/{row.id}/model-input?v={file_version(path)}')
            metadata = metadata_for(row)
            image['content_id'] = metadata.get('standardization', {}).get('output_sha256', '')
            image['geometry'] = metadata.get('geometry', image['geometry'])
            image['intensity'] = metadata.get('intensity') or metadata.get('dicom_intensity', {})
            image['slice_provenance'] = provenance_for(image, row)
            if row.series_type.upper() == 'DWI':
                values = diffusion_b_values(metadata, image['volume_count'])
                if values is not None:
                    image['diffusion_b_values'] = values
            sources.append({'id': f'series-{row.id}', 'label': row.series_description or row.series_type,
                'examination_id': examination_id,
                'kind': SERIES_KINDS.get(row.series_type.upper(), 'other'), 'stage': 'original',
                'series_id': row.id, 'job_id': None, 'job_no': None, 'review_status': row.review_status,
                'is_current': True, 'editable': False, 'image': image, 'masks': []})
        except (OSError, ValueError, nib.filebasedimages.ImageFileError, storage.StorageError):
            warnings.append(f'{row.series_type} 序列 {row.id} 的体积文件不可读取')
    successful = [job for job in history if job.status == 'succeeded' and job.output_path
        and (job_id is None or job.id == job_id) and (selected_ids is None or job_id is not None)]
    # Keep current results and the newest history; selecting a specific job is unbounded by this list.
    selected = successful if job_id is not None else [job for index, job in enumerate(successful)
        if index < 20 or job.id in current_ids]
    for job in selected:
        phase = (job.result or {}).get('phase', '')
        for item in job_sources(job):
            kind = item.get('kind', '')
            if kind not in KIND_LABELS:
                continue
            if selected_kinds is not None and kind not in selected_kinds:
                continue
            try:
                relative = item['image']
                image = volume_info(artifact_path(job, relative), job_volume_url(examination_id, job, kind, 'image', relative))
                image['content_id'] = next((a.get('sha256', '') for a in job.result.get('artifacts', []) if a.get('path') == relative), '')
                metadata = item.get('metadata', {})
                original = original_series.get(item.get('series_id'))
                reference_id = metadata.get('reference_id', '')
                if not reference_id:
                    # Historical outputs retain the source's physical frame;
                    # this does not invent a missing cross-modality transform.
                    if original:
                        reference_id = metadata_for(original).get('reference_id', '')
                image['geometry'] = {**image['geometry'], 'reference_id': reference_id,
                                     'to_reference_lps': metadata.get('to_reference_lps')}
                image['intensity'] = result_display_intensity(job, item)
                image['slice_provenance'] = provenance_for(image, original) if original else None
                if kind == 'dwi' and image['content_id']:
                    snapshot = (job.input_snapshot or {}).get('series', {}).get('dwi', {})
                    if image['content_id'] == snapshot.get('sha256') and item.get('series_id') == snapshot.get('series_id'):
                        values = diffusion_b_values(snapshot.get('model_input_metadata') or {}, image['volume_count'])
                        if values is not None:
                            image['diffusion_b_values'] = values
                masks = []
                expected_zones = set(result_mask_zones(phase, kind))
                for zone in ZONES:
                    relative = item.get('masks', {}).get(zone)
                    if relative:
                        masks.append({'zone': zone, 'label': ZONE_LABELS[zone],
                                      'content_id': next((a.get('sha256', '') for a in job.result.get('artifacts', []) if a.get('path') == relative), ''),
                                      **volume_info(
                            artifact_path(job, relative), job_volume_url(examination_id, job, kind, zone, relative))})
                editable = (job.id in current_ids and phase in {'segmentation', 'alignment'}
                            and {mask['zone'] for mask in masks} == expected_zones
                            and not active and not importing and not (exam.workflow or {}).get('archived_report_id'))
                sources.append({'id': f'job-{job.id}-{kind}',
                    'examination_id': examination_id,
                    'label': (f'CT 分割参考掩膜 · {job.job_no}' if phase == 'segmentation' and kind == 'ct'
                              else f'{KIND_LABELS[kind]} · {PHASE_LABELS.get(phase, phase)} · {job.job_no}'),
                    'kind': kind, 'stage': phase, 'series_id': item.get('series_id'), 'job_id': job.id,
                    'job_no': job.job_no, 'mask_revision': ((job.result or {}).get('revision') or {}).get('id', ''),
                    'review_status': (job.result or {}).get('review_status', 'pending'),
                    'is_current': job.id in current_ids,
                    'editable': editable,
                    'can_remap_mri': editable and kind == 't2w' and supports_mri_remap(job.result),
                    'image': image, 'masks': masks})
            except (KeyError, TypeError, OSError, ValueError, HTTPException, nib.filebasedimages.ImageFileError):
                warnings.append(f'{job.job_no} 的 {KIND_LABELS[kind]} 结果文件不可读取')
    return {'examination_id': exam.id, 'patient_id': exam.patient_id, 'patient_name': patient.name if patient else '',
        'exam_number': exam.exam_number, 'sources': sources, 'warnings': warnings, 'mask_patch_limit': MAX_MASK_PATCH_VOXELS}


def ready_job_source(db: Session, examination_id: int, job_id: int, kind: str) -> tuple[AnalysisJob, dict]:
    exam_record(db, examination_id)
    job = db.get(AnalysisJob, job_id)
    if job is None or job.examination_id != examination_id or job.status != 'succeeded':
        raise HTTPException(404, '分析结果不存在')
    source = next((value for value in job_sources(job) if value.get('kind') == kind), None)
    if source is None:
        raise HTTPException(404, '结果模态不存在')
    return job, source


@router.get('/examinations/{examination_id}/reading/jobs/{job_id}/{kind}/prostate-range')
def read_prostate_slice_range(examination_id: int, job_id: int, kind: str,
    mask_revision: str = Query('', max_length=64), user=Depends(clinical), db: Session = Depends(db_session)):
    from app.modules.analysis.contracts import AnalysisError

    job, source = ready_job_source(db, examination_id, job_id, kind)
    result = job.result or {}
    if result.get('phase') not in {'segmentation', 'alignment'}:
        raise HTTPException(404, '该阶段没有前列腺范围')
    if mask_revision != (result.get('revision') or {}).get('id', ''):
        raise HTTPException(409, '前列腺掩膜版本已变化，请重新打开阅片')
    relative = source.get('masks', {}).get('wg')
    if not relative:
        return None
    try:
        image_path = artifact_path(job, source.get('image'))
        geometry = volume_info(image_path, '')['geometry']
        if not geometry['spatial_verified']:
            return None
        paths = {zone: artifact_path(job, path) for zone, path in source['masks'].items()}
        return range_response(geometry, display_layer_counts(result, source, geometry, image_path, paths))
    except (AnalysisError, OSError, ValueError, EOFError, nib.filebasedimages.ImageFileError):
        raise HTTPException(422, '前列腺掩膜不可读取或与影像空间不一致') from None


@router.get('/examinations/{examination_id}/reading/jobs/{job_id}/{kind}/{role}')
def read_volume(examination_id: int, job_id: int, kind: str, role: Literal['image', 'wg', 'pz', 'tz'], request: Request,
    user=Depends(clinical), db: Session = Depends(db_session)):
    job, source = ready_job_source(db, examination_id, job_id, kind)
    relative = source.get('image') if role == 'image' else source.get('masks', {}).get(role)
    path = artifact_path(job, relative)
    if not path.name.lower().endswith(('.nii', '.nii.gz')):
        raise HTTPException(404, '结果不是 NIfTI 影像')
    from .streaming import slice_response
    return slice_response(path, request) or FileResponse(path, media_type='application/octet-stream', filename=path.name)


class VoxelChange(BaseModel):
    model_config = ConfigDict(extra='forbid')
    index: StrictInt = Field(ge=0, le=9_223_372_036_854_775_807)
    label: StrictInt = Field(ge=0, le=3)


class MaskRevisionBase(BaseModel):
    model_config = ConfigDict(extra='forbid')
    job_id: StrictInt = Field(gt=0)
    kind: Literal['t2w', 'ct', 'pet', 'dwi', 'adc']
    base_source_id: str = Field(min_length=1, max_length=100)
    base_grid_id: str = Field(min_length=1, max_length=64)
    base_image_content_id: str = Field(min_length=1, max_length=64)
    base_mask_revision: str | None = Field(default=None, max_length=64)


class MaskRevisionInput(MaskRevisionBase):
    changes: list[VoxelChange] = Field(min_length=1, max_length=5_000_000)


class BinaryVoxelChange(VoxelChange):
    label: StrictInt = Field(ge=0, le=1)


class MaskPatchInput(MaskRevisionBase):
    masks: dict[Literal['wg', 'pz', 'tz'], Annotated[list[BinaryVoxelChange], Field(min_length=1, max_length=MAX_MASK_PATCH_VOXELS)]] = Field(min_length=1, max_length=3)

    @model_validator(mode='after')
    def limit_total_changes(self):
        if sum(map(len, self.masks.values())) > MAX_MASK_PATCH_VOXELS:
            raise ValueError('标注差异数据过大，请分批保存')
        return self


class MriRemapInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    mask_revision: str = Field(max_length=64)


@router.post('/examinations/{examination_id}/reading/jobs/{job_id}/remap-mri', status_code=201)
def remap_mri(examination_id: int, job_id: int, payload: MriRemapInput, request: Request,
    user=Depends(clinical), db: Session = Depends(db_session)):
    from .remapping import remap_mri_masks
    return remap_mri_masks(db, request, user, examination_id, job_id, payload.mask_revision)


@router.post('/examinations/{examination_id}/reading/revisions/files', status_code=201)
def save_mask_files(examination_id: int, request: Request, job_id: int = Form(gt=0),
    kind: Literal['t2w', 'ct', 'pet', 'dwi', 'adc'] = Form(),
    base_source_id: str = Form(min_length=1, max_length=100), mask_files: list[UploadFile] = File(),
    base_grid_id: str = Form(min_length=1, max_length=64),
    base_image_content_id: str = Form(min_length=1, max_length=64),
    base_mask_revision: Annotated[str | None, Form(max_length=64)] = None,
    display_counts: Annotated[str | None, Form(max_length=512_000)] = None,
    user=Depends(clinical), db: Session = Depends(db_session)):
    from types import SimpleNamespace
    from app.modules.imaging.storage import _native_temp
    from .revisions import save_revision
    expected = {f'{zone}{extension}': zone for zone in ZONES for extension in ('.nii', '.nii.gz')}
    provided = {expected.get(file.filename) for file in mask_files}
    if len(mask_files) != len(provided) or (provided != set(ZONES) and (kind != 'ct' or provided != {'wg'})):
        raise HTTPException(422, '请提供与当前结果图层对应的 NIfTI 掩膜文件')
    with _native_temp() as directory:
        paths = {}
        for file in mask_files:
            path = Path(directory) / file.filename
            with path.open('wb') as target:
                import shutil
                shutil.copyfileobj(file.file, target, length=1024 * 1024)
            paths[expected[file.filename]] = path
        payload = SimpleNamespace(job_id=job_id, kind=kind, base_source_id=base_source_id,
            base_grid_id=base_grid_id, base_image_content_id=base_image_content_id, base_mask_revision='' if base_mask_revision == 'initial' else base_mask_revision)
        return save_revision(db, request, user, examination_id, payload, replacement_paths=paths,
                             display_counts=display_counts)


@router.post('/examinations/{examination_id}/reading/revisions', status_code=201)
def save_mask_revision(examination_id: int, payload: MaskRevisionInput, request: Request,
    user=Depends(clinical), db: Session = Depends(db_session)):
    from .revisions import save_revision
    return save_revision(db, request, user, examination_id, payload)


@router.post('/examinations/{examination_id}/reading/revisions/patch', status_code=201)
def save_mask_patch(examination_id: int, payload: MaskPatchInput, request: Request,
    user=Depends(clinical), db: Session = Depends(db_session)):
    from .revisions import save_revision
    return save_revision(db, request, user, examination_id, payload, mask_changes=payload.masks)
