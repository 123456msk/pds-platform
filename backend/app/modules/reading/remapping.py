"""Reproject saved MRI masks without changing the current alignment transform."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory

import nibabel as nib
import numpy as np
import SimpleITK as sitk
from fastapi import HTTPException

from app.core import storage
from app.core.security import audit
from app.models import now
from app.modules.analysis.algorithms.alignment.transforms import affine_transform, reference_grid, sample_mask, transform_matrix
from app.modules.analysis.artifacts import cached_sha256, file_version, sha256
from app.modules.analysis.contracts import MaskSet, ZONES, mask_filename
from app.modules.analysis.geometry import validate_masks
from app.modules.imaging.spatial import describe_image

from .api import result_sources, supports_mri_remap
from .revisions import _inside, _load_masks, _mask_layers, _reference_image, _refresh_mapped_coverage, _write_mask, lock_editable_job


def _mr_sampling_transform(item, manifest, common_id, mr_to_ct, artifacts, verify):
    """Recover this target's own fixed-to-moving transform from the same alignment."""
    kind = item['kind']
    metadata = item.get('metadata') or {}
    target_to_mri = None
    if common_id and metadata.get('reference_id') == common_id and metadata.get('to_reference_lps') is not None:
        target_to_ct = np.asarray(metadata['to_reference_lps'], dtype=float)
        affine_transform(target_to_ct)
        target_to_mri = np.linalg.solve(mr_to_ct, target_to_ct)
        chain = metadata.get('transform_chain') or []
        if chain and (len(chain) != 1 or chain[0].get('direction') != 'source_LPS_mm_to_reference_LPS_mm'
                or chain[0].get('to_reference_id') != common_id
                or not np.allclose(chain[0].get('matrix'), target_to_ct, rtol=0, atol=1e-5)):
            raise HTTPException(409, f'{kind.upper()} 配准链与保存的空间关系不一致，请重新对齐')

    filename = f'{kind}_target_to_t2w.tfm'
    recorded = metadata.get('transform_file')
    relative = (Path(manifest).parent.parent / filename).as_posix()
    if recorded:
        if Path(recorded).name != filename:
            raise HTTPException(409, f'{kind.upper()} 配准文件的方向不明确，请重新对齐')
        # Old providers stored absolute paths; read only a verified job artifact.
        if recorded in artifacts:
            relative = recorded
    if recorded or relative in artifacts:
        if metadata.get('transform_direction', 'fixed_LPS_to_moving_LPS') != 'fixed_LPS_to_moving_LPS':
            raise HTTPException(409, f'{kind.upper()} 配准文件方向与原对齐不一致，请重新对齐')
        if relative not in artifacts:
            raise HTTPException(409, f'{kind.upper()} 配准文件缺失，请重新对齐')
        transform = sitk.ReadTransform(str(verify(relative)))
        matrix = transform_matrix(transform)
        if target_to_mri is not None and not np.allclose(matrix, target_to_mri, rtol=0, atol=1e-5):
            raise HTTPException(409, f'{kind.upper()} 配准文件与原对齐链不一致，请重新对齐')
        return transform
    if target_to_mri is not None:
        return affine_transform(target_to_mri)
    return None


def _saved_transforms(result, sources, artifacts, verify):
    manifests = [path for path in artifacts if Path(path).parts[-2:] == ('transforms', 'manifest.json')]
    if not manifests:
        raise HTTPException(409, '当前结果缺少配准变换，请重新对齐')
    if len(manifests) != 1:
        raise HTTPException(409, '当前结果有多个配准变换清单，请重新对齐')
    manifest = manifests[0]
    data = json.loads(verify(manifest).read_text(encoding='utf-8'))
    if data.get('coordinate_system') != 'LPS_mm':
        raise HTTPException(409, '当前配准变换缺少明确的物理坐标规则，请重新对齐')
    mr_to_ct = np.asarray(data.get('mri_to_ct_lps'), dtype=float)
    affine_transform(mr_to_ct)
    if 'ct' not in sources or 't2w' not in sources:
        raise HTTPException(409, '当前对齐结果缺少 MRI 或 CT，请重新对齐')
    common_id = data.get('reference_id')
    mri_metadata = sources['t2w'].get('metadata') or {}
    ct_metadata = sources['ct'].get('metadata') or {}
    if not common_id and mri_metadata.get('reference_id') == ct_metadata.get('reference_id'):
        common_id = mri_metadata.get('reference_id')
    for metadata, expected in ((mri_metadata, mr_to_ct), (ct_metadata, np.eye(4))):
        if metadata.get('to_reference_lps') is not None and common_id:
            to_reference = np.asarray(metadata['to_reference_lps'], dtype=float)
            affine_transform(to_reference)
            if metadata.get('reference_id') != common_id or not np.allclose(to_reference, expected, rtol=0, atol=1e-5):
                raise HTTPException(409, 'MRI 与 CT 的参考空间和原对齐清单不一致，请重新对齐')
    transforms = {'ct': affine_transform(np.linalg.inv(mr_to_ct))}
    skipped = []
    status = result.get('pet_alignment_status') or data.get('pet_alignment_status')
    if status and status != 'aligned':
        skipped.append({'kind': 'pet', 'reason': '原对齐未核验 CT 与 PET 的空间关系'})
    elif 'pet' in sources or status == 'aligned':
        if 'pet' not in sources:
            raise HTTPException(409, '原对齐的 PET 影像缺失，请重新对齐')
        if data.get('ct_to_pet_lps') is None and status is None:
            skipped.append({'kind': 'pet', 'reason': '原对齐未保存 CT 到 PET 的空间变换'})
        else:
            ct_to_pet = np.asarray(data.get('ct_to_pet_lps'), dtype=float)
            affine_transform(ct_to_pet)
            transforms['pet'] = affine_transform(np.linalg.inv(ct_to_pet @ mr_to_ct))
    for kind, item in sources.items():
        if kind in ('t2w', 'ct', 'pet'):
            continue
        if kind in ('dwi', 'adc'):
            transform = _mr_sampling_transform(item, manifest, common_id, mr_to_ct, artifacts, verify)
            if transform is not None:
                transforms[kind] = transform
                continue
        skipped.append({'kind': kind, 'reason': '原对齐未保存可核验的 MRI 与该模态之间的空间变换'})
    return transforms, skipped, artifacts[manifest]['sha256']


def _saved_mri_masks(root, source, verify):
    verify(source['image'])
    zones = _mask_layers('alignment', source)
    for path in source['masks'].values():
        verify(path)
    geometry = describe_image(_reference_image(root, source))
    if not geometry['spatial_verified']:
        raise HTTPException(422, 'MRI 空间信息无效，请重新对齐')
    reference = reference_grid(geometry)
    _, arrays = _load_masks(root, source, zones)
    if not np.any(arrays['wg']):
        raise HTTPException(422, 'MRI 完整前列腺掩膜为空，请保存有效掩膜后重试')
    masks = {}
    for zone, array in arrays.items():
        mask = sitk.GetImageFromArray(array.transpose(2, 1, 0))
        mask.CopyInformation(reference)
        masks[zone] = mask
    return masks


def _remap_target(result, item, root, work, destination, masks, target_to_mri, revision, artifacts, verify):
    kind = item['kind']
    image_path = verify(item['image'])
    image = _reference_image(root, item)
    geometry = describe_image(image)
    if not geometry['spatial_verified']:
        raise HTTPException(422, f'{kind.upper()} 空间信息无效，请重新对齐')
    reference = reference_grid(geometry)
    paths, relative_paths = {}, {}
    for zone in ZONES:
        projected = sample_mask(masks[zone], reference, target_to_mri, canonical=kind in ('ct', 'pet'))
        labels = sitk.GetArrayViewFromImage(projected).transpose(2, 1, 0)
        if zone == 'wg':
            if not np.any(labels):
                raise HTTPException(422, f'MRI 全腺掩膜超出 {kind.upper()} 影像覆盖范围，请检查修改位置')
            _refresh_mapped_coverage(result, item, labels, geometry)
        filename = mask_filename(kind, zone)
        path = work / filename
        _write_mask(path, image, labels)
        relative = (destination / filename).relative_to(root).as_posix()
        paths[zone], relative_paths[zone] = path, relative
        artifacts[relative] = {'id': hashlib.sha256(relative.encode()).hexdigest()[:20], 'path': relative,
            'filename': filename, 'size_bytes': path.stat().st_size, 'sha256': sha256(path)}
    validation = validate_masks(MaskSet(item['series_id'], kind, image_path, paths))
    validation['artifact_sha256'] = {
        role: artifacts[path]['sha256'] for role, path in {'image': item['image'], **relative_paths}.items()}
    item['masks'] = relative_paths
    item['validation'] = validation
    item['metadata'] = {**item.get('metadata', {}), 'remap_revision': revision}
    item['metadata'].pop('manual_revision', None)


def remap_mri_masks(db, request, user, examination_id, job_id, mask_revision):
    exam, job, phase = lock_editable_job(db, examination_id, job_id)
    if phase != 'alignment' or not supports_mri_remap(job.result):
        raise HTTPException(409, '仅支持在当前质心对齐结果中重新映射 MRI 掩膜')
    result = deepcopy(job.result)
    if mask_revision != (result.get('revision') or {}).get('id', ''):
        raise HTTPException(409, '掩膜版本已更新，请重新打开阅片工作台')
    root = storage.absolute_path(job.volume_id, job.output_path)
    sources = {item['kind']: item for item in result_sources(result)}
    artifacts = {entry['path']: entry for entry in result.get('artifacts', [])}
    checked = {}

    def verify(relative):
        path = _inside(root, relative)
        digest = (artifacts.get(relative) or {}).get('sha256')
        if not digest or not path.is_file():
            raise HTTPException(409, '当前对齐产物缺失，请重新对齐')
        version = file_version(path)
        if cached_sha256(path) != digest or file_version(path) != version:
            raise HTTPException(409, '当前对齐产物已变化，请重新打开阅片工作台')
        checked[path] = version
        return path

    revision_id, timestamp = secrets.token_hex(8), now()
    revision_root = _inside(root, 'mask-revisions')
    destination = revision_root / f'{job.id}-{revision_id}'
    source_id = f'job-{job.id}-t2w'
    try:
        transforms, skipped, transform_sha = _saved_transforms(result, sources, artifacts, verify)
        source = sources['t2w']
        masks = _saved_mri_masks(root, source, verify)
        modalities = list(transforms)
        revision = {'id': revision_id, 'source_id': source_id, 'kind': 't2w',
            'edit_format': 'mri_remap', 'base_mask_revision': mask_revision, 'mapped_modalities': modalities,
            'skipped_modalities': skipped,
            'transform_sha256': transform_sha, 'edited_by': user.id, 'edited_at': timestamp.isoformat(),
            'target_to_t2w_lps': {kind: transform_matrix(transform).tolist() for kind, transform in transforms.items()},
            'source_mask_sha256': {zone: artifacts[path]['sha256'] for zone, path in source['masks'].items()}}
        revision_root.mkdir(exist_ok=True)
        with TemporaryDirectory(prefix='.pending-', dir=revision_root) as temporary:
            work = Path(temporary) / 'masks'
            work.mkdir()
            for kind, transform in transforms.items():
                _remap_target(result, sources[kind], root, work, destination, masks, transform, revision, artifacts, verify)
            if any(file_version(path) != version for path, version in checked.items()):
                raise HTTPException(409, '映射期间产物已变化，请重新打开阅片工作台')
            result.update(review_status='not_required', edited_by=user.id, edited_at=timestamp.isoformat(),
                edits=[*(result.get('edits') or []), revision], revision=revision, artifacts=list(artifacts.values()))
            result.pop('confirmed_by', None)
            result.pop('confirmed_at', None)
            job.stage = 'MRI 掩膜已重新映射'
            job.result = result
            audit(db, request, user, '重新映射 MRI 掩膜', job.job_no, '、'.join(kind.upper() for kind in modalities))
            db.flush()
            work.rename(destination)
            db.commit()
    except (OSError, ValueError, TypeError, nib.filebasedimages.ImageFileError, RuntimeError) as error:
        raise HTTPException(422, '无法读取或映射对齐产物，请检查当前掩膜和影像网格') from error

    from app.modules.analysis.workflow import state
    workflow = state(db, exam)
    return {'job_id': job.id, 'source_id': source_id, 'mask_revision': revision_id,
        'review_status': 'not_required', 'is_current': True, 'can_confirm': not workflow['problems'],
        'workflow': workflow, 'validation_issues': [], 'mapped_modalities': modalities, 'skipped_modalities': skipped}
