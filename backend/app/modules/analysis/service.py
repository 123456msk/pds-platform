"""Analysis submission, input snapshots and immutable source verification."""
from pathlib import Path
import nibabel as nib
from fastapi import HTTPException
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session
from app.core import storage
from app.models import AnalysisJob, Examination, ImagingSeries, ImagingStudy, ImportJob, Patient
from app.modules.imaging.review import supports_analysis_shape
from app.modules.imaging.storage import model_input_metadata, public_metadata
from .artifacts import (
    VerifiedArtifacts, cached_sha256, copy_with_digest, current_cached_digest, file_version,
)
from .contracts import AnalysisError, FILE_PREFIX, PipelineContext, VolumeInput
from .schemas import AnalysisInput

ACTIVE = ['queued', 'running']
SERIES_TYPES = {'t2w': 'T2WI', 'ct': 'CT', 'pet': 'PET', 'dwi': 'DWI', 'adc': 'ADC'}
ACTIVE_IMPORTS = ('uploading', 'queued', 'parsing', 'converting')
REVIEW_REQUIRED = '请先完成本次检查的全部影像核查'


def ensure_analysis_idle(db: Session, examination_id: int, *, flow_id=None, allow_prediction=False):
    exam = db.get(Examination, examination_id)
    flow = ((exam.workflow or {}).get('one_click') or {}) if exam else {}
    if flow.get('status') in ACTIVE and flow.get('id') != flow_id:
        raise HTTPException(409, '一键分析正在执行，请等待流程结束后再修改')
    check = select(func.count()).select_from(AnalysisJob).where(
        AnalysisJob.examination_id == examination_id, AnalysisJob.status.in_(ACTIVE))
    if allow_prediction:
        phase = AnalysisJob.input_snapshot['phase'].as_string()
        check = check.where(or_(phase.is_(None), phase != 'prediction'))
    active = db.scalar(check)
    if active:
        raise HTTPException(409, 'AI 分析正在排队或执行，请等待结束或取消后再修改影像')


def snapshot_inputs(db: Session, exam: Examination, payload: AnalysisInput) -> dict:
    patient = db.get(Patient, exam.patient_id)
    if patient is None:
        raise HTTPException(404, '患者不存在')
    result = payload.model_dump()
    result['clinical'] = {**(result.get('clinical') or {}), 'age': patient.age}
    result['series'] = {}
    for kind, required_type in SERIES_TYPES.items():
        series_id = getattr(payload, f'{kind}_series_id')
        if series_id is None:
            continue
        series = db.scalar(select(ImagingSeries).join(ImagingStudy).where(ImagingSeries.id == series_id,
            ImagingStudy.examination_id == exam.id))
        if series is None:
            raise HTTPException(400, f'{kind.upper()} 序列不存在或不属于本次检查')
        if series.series_type != required_type:
            raise HTTPException(400, f'所选 {kind.upper()} 序列分类不正确')
        if series.review_status != 'confirmed' or series.parse_status != 'ready' or series.conversion_status != 'ready':
            raise HTTPException(409, f'{kind.upper()} 尚未完成序列核查或 NIfTI 转换')
        image = storage.absolute_path(series.volume_id, series.nifti_path)
        if not image.is_file():
            raise HTTPException(409, f'{kind.upper()} 模型输入缺失，请重新转换')
        shape = list(nib.load(str(image)).shape)
        if not supports_analysis_shape(shape, allow_multiple_frames=kind == 'dwi'):
            raise HTTPException(422, f'{kind.upper()} 需要 3D 影像，DWI 可使用 4D 影像')
        metadata = model_input_metadata(series)
        if not metadata.get('geometry', {}).get('spatial_verified'):
            raise HTTPException(422, f"{kind.upper()}：" + '；'.join(metadata.get('geometry', {}).get('issues', ['影像空间信息未核验'])))
        if metadata['geometry'].get('canonical_orientation') != 'LPI':
            raise HTTPException(409, f'{kind.upper()} 尚未完成标准方向转换，请等待影像整理完成')
        if kind == 'dwi' and payload.dwi_registration_volume is not None and payload.dwi_registration_volume >= (shape[3] if len(shape) == 4 else 1):
            raise HTTPException(422, 'DWI 配准影像组超出第四维范围')
        archive = storage.absolute_path(series.volume_id, series.relative_path) if series.file_format == 'dicom' else None
        result['series'][kind] = {'series_id': series.id, 'series_type': required_type, 'volume_id': series.volume_id,
            'nifti_path': series.nifti_path, 'sha256': cached_sha256(image), 'shape': shape,
            'archive_path': series.relative_path if archive else '', 'archive_sha256': cached_sha256(archive) if archive and archive.is_file() else '',
            'model_input_metadata': metadata}
    from app.modules.imaging.spatial import CONTRACT_VERSION, validate_range
    result['spatial_contract'] = CONTRACT_VERSION
    result['range_geometry'] = {}
    for kind, key, selected in [('t2w', 'mri_range', payload.mri_range), ('ct', 'ct_range', payload.ct_range)]:
        if selected is not None:
            try:
                result['range_geometry'][key] = validate_range(selected.model_dump(), result['series'][kind]['model_input_metadata']['geometry'])
            except ValueError as error:
                raise HTTPException(422, f'{kind.upper()}：{error}') from error
    return result


def materialize(snapshot: dict, root: Path, job_root: Path, model_root: Path, checkpoint, timeout: int,
                *, verified_artifacts: VerifiedArtifacts | None = None, input_staging: Path | None = None) -> PipelineContext:
    """Stage the run's shared model inputs once per job; published as <job>/input/."""
    verified = {} if verified_artifacts is None else verified_artifacts
    staging = input_staging or job_root / '.input-staging'
    shared_inputs = job_root / 'input'
    volumes = {}
    for kind, value in snapshot['series'].items():
        checkpoint()
        source = storage.absolute_path(value['volume_id'], value['nifti_path'])
        if not source.is_file():
            raise AnalysisError(f'{kind.upper()} 输入已不存在')
        image = (shared_inputs if shared_inputs.is_dir() else staging) / f'{FILE_PREFIX[kind]}.nii.gz'
        image.parent.mkdir(parents=True, exist_ok=True)
        # The same run materialized its inputs in an earlier phase; reverify
        # the exact bytes instead of copying a second copy per phase.
        try:
            if not image.is_file():
                if image.parent == shared_inputs:
                    raise ValueError('流程共享输入缺失')
                verified[image.resolve()] = copy_with_digest(source, image, value['sha256'], checkpoint)
            else:
                checksum = current_cached_digest(image, verified) or cached_sha256(image)
                if checksum != value['sha256']:
                    raise ValueError('影像摘要与任务快照不一致')
                verified[image.resolve()] = (file_version(image), checksum)
        except (OSError, ValueError) as error:
            raise AnalysisError(f'{kind.upper()} 影像已发生变化，请重新核查后提交') from error
        # Immutable view of the exact standard volume the viewer
        # sees. Model-specific tensor preparation belongs to its provider.
        header_image = nib.load(str(image))
        import numpy as np
        qform, qcode = header_image.header.get_qform(coded=True)
        sform, scode = header_image.header.get_sform(coded=True)
        from app.modules.imaging.spatial import describe_image
        descriptor = describe_image(header_image)
        if descriptor.get('canonical_orientation') != 'LPI' or not (int(qcode) and int(scode)) or not np.allclose(qform, sform, atol=1e-4, rtol=0):
            raise AnalysisError('模型输入不是统一方向的标准影像，请重新准备影像')
        archive = storage.absolute_path(value['volume_id'], value['archive_path']) if value['archive_path'] else None
        if archive and (not archive.is_file() or cached_sha256(archive) != value['archive_sha256']):
            raise AnalysisError(f'{kind.upper()} 原始归档已发生变化')
        volumes[kind] = VolumeInput(value['series_id'], kind, image, archive, value)
    return PipelineContext(root=root, volumes=volumes, request=snapshot, model_root=model_root,
                           job_root=job_root, checkpoint=checkpoint, timeout_seconds=timeout,
                           verified_artifacts=verified, input_staging=staging)


def available_inputs(db: Session, examination_id: int) -> list[dict]:
    rows = db.scalars(select(ImagingSeries).join(ImagingStudy).where(ImagingStudy.examination_id == examination_id)
        .order_by(ImagingSeries.id)).all()
    result = []
    for series in rows:
        shape = []
        metadata = {}
        try:
            if series.nifti_path and series.parse_status == 'ready' and series.conversion_status == 'ready':
                shape = list(nib.load(str(storage.absolute_path(series.volume_id, series.nifti_path))).shape)
                metadata = model_input_metadata(series)
        except (OSError, ValueError, TypeError, AttributeError, nib.filebasedimages.ImageFileError, storage.StorageError):
            shape, metadata = [], {}
        geometry = metadata.get('geometry', {})
        result.append({'id': series.id, 'modality': series.modality, 'series_type': series.series_type, 'description': series.series_description,
            'shape': shape, 'review_status': series.review_status, 'conversion_status': series.conversion_status,
            'parse_status': series.parse_status,
            'can_analyze': series.series_type in SERIES_TYPES.values() and series.review_status == 'confirmed'
                and series.parse_status == 'ready' and series.conversion_status == 'ready'
                and supports_analysis_shape(shape, allow_multiple_frames=series.series_type == 'DWI')
                and all(size > 0 for size in shape) and bool(geometry.get('spatial_verified'))
                and geometry.get('canonical_orientation') == 'LPI',
            'geometry': geometry, 'model_input_metadata': public_metadata(metadata)})
    return result


def input_readiness(db: Session, examination_id: int) -> dict:
    """Assess the entire examination before choosing any provider's inputs.

    Include unclassified and optional series: selecting three good inputs must
    not hide an additional series still awaiting review. These checks only read
    NIfTI headers and metadata, never the voxel arrays used by the viewer.
    """
    rows = available_inputs(db, examination_id)
    imports = db.scalar(select(func.count()).select_from(ImportJob).where(
        ImportJob.examination_id == examination_id, ImportJob.status.in_(ACTIVE_IMPORTS))) or 0
    pending = sum(not row['can_analyze'] for row in rows)
    reviewed = bool(rows) and not pending and not imports
    selected = {}
    problems = [] if reviewed else [REVIEW_REQUIRED]
    for kind, label in SERIES_TYPES.items():
        candidates = [row for row in rows if row['series_type'] == label and row['can_analyze']]
        selected[kind] = candidates[0]['id'] if len(candidates) == 1 else None
        if reviewed and selected[kind] is None and (kind in ('t2w', 'ct', 'pet') or len(candidates) > 1):
            problem = (f'{label} 有多个可用序列，请在核查页保留需要分析的一组'
                if len(candidates) > 1 else '请完成必需影像的导入与核查')
            if problem not in problems:
                problems.append(problem)
    return {'series': rows, 'selected_series': selected, 'problems': problems,
        'images_reviewed': reviewed, 'analysis_enabled': not problems,
        'images_pending': pending, 'active_imports': imports}
