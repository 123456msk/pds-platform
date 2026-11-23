"""Orchestration contains no concrete model calls or HTTP/database operations."""
import hashlib
import shutil
from dataclasses import asdict
from pathlib import Path
from .artifacts import current_cached_digest, file_version, sha256
from .contracts import AnalysisError, ZONES
from .geometry import validate_masks
from .image_inputs import alignment_ranges


ANALYSIS_MASK_VALIDATION_VERSION = 2


def _standard_grid(context, masks):
    from app.modules.imaging.spatial import describe_path
    source = context.volumes.get(masks.kind)
    if source is None or masks.series_id != source.series_id:
        raise AnalysisError('模型输出与本次分析输入序列不一致')
    expected = describe_path(source.image)
    actual = describe_path(masks.image)
    if (not expected['spatial_verified'] or expected['canonical_orientation'] != 'LPI'
            or actual['grid_id'] != expected['grid_id']):
        raise AnalysisError('模型输出必须恢复到对应标准影像的完整网格')
    if masks.image.resolve() != source.image.resolve():
        def digest(path):
            return current_cached_digest(path, context.verified_artifacts) or sha256(path)
        if digest(masks.image) != digest(source.image):
            raise AnalysisError('模型结果影像必须保留标准输入的原始强度与内容')
    return expected


def _mask_artifacts(masks):
    return {'image': masks.image, **masks.masks}


def validate_standard_output(context, masks, inherited=None, *, require_model_topology=False):
    """Validate the output lattice, reusing voxel checks only for identical files."""
    expected = _standard_grid(context, masks)
    if (inherited and inherited.get('analysis_mask_validation_version') == ANALYSIS_MASK_VALIDATION_VERSION
            and (not require_model_topology or inherited.get('model_topology_validated'))
            and inherited.get('standard_grid_id') == expected['grid_id'] and set(masks.masks) == set(ZONES)):
        digests = {role: current_cached_digest(path, context.verified_artifacts)
                   for role, path in _mask_artifacts(masks).items()}
        if all(digests.values()) and digests == inherited.get('artifact_sha256'):
            return dict(inherited)
    validation = validate_masks(masks, require_model_topology=require_model_topology)
    validation.update(standard_grid_id=expected['grid_id'], head_to_foot=expected['head_to_foot'],
        analysis_mask_validation_version=ANALYSIS_MASK_VALIDATION_VERSION,
        model_topology_validated=require_model_topology)
    return validation


def _final_relative_mapper(context, stage_rel: str):
    """Map workspace/staging paths onto their final location relative to the job root."""
    root = context.root.resolve()
    job = context.job_root.resolve()
    staging = (context.input_staging or context.job_root / '.input-staging').resolve()

    def mapper(path):
        resolved = Path(path).resolve()
        if resolved.is_relative_to(root):
            return f'{stage_rel}/' + resolved.relative_to(root).as_posix()
        if resolved.is_relative_to(staging):
            return 'input/' + resolved.relative_to(staging).as_posix()
        if resolved.is_relative_to(job):
            return resolved.relative_to(job).as_posix()
        raise AnalysisError('结果文件超出当前分析流程目录')

    return mapper


def _job_artifact_index(context, stage_rel: str, previous):
    """Index this attempt and its inputs, without claiming unrelated history."""
    entries = {}

    def add(path, relative):
        if relative in entries or not path.is_file():
            return
        digest = current_cached_digest(path, context.verified_artifacts) or sha256(path)
        entries[relative] = {'id': hashlib.sha256(relative.encode()).hexdigest()[:20],
            'path': relative, 'filename': path.name, 'size_bytes': path.stat().st_size, 'sha256': digest}

    for path in sorted(context.root.rglob('*')):
        parts = path.relative_to(context.root).parts
        if not any(part.startswith('.') for part in parts):
            add(path, f'{stage_rel}/' + path.relative_to(context.root).as_posix())
    mapper = _final_relative_mapper(context, stage_rel)
    for volume in context.volumes.values():
        add(volume.image, mapper(volume.image))
    job_root = context.job_root.resolve()
    for artifact in previous.get('artifacts', []):
        relative = artifact['path']
        path = (job_root / relative).resolve()
        if path.is_relative_to(job_root):
            add(path, relative)
    return list(entries.values())



def _relative_result(value, mapper):
    if isinstance(value, Path):
        return mapper(value)
    if isinstance(value, str):
        candidate = Path(value)
        if candidate.is_absolute():
            try:
                return mapper(candidate)
            except AnalysisError:
                return value
        return value
    if isinstance(value, dict):
        return {key: _relative_result(item, mapper) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_relative_result(item, mapper) for item in value]
    return value


def run_phase(context, providers, phase, previous=None, progress=None, *, stage_rel: str):
    """Publish one immutable analysis stage."""
    from .contracts import MaskSet, RangeSelection
    previous = previous or {}
    checked = []

    def check_masks(masks, entry, *, inherited=False, require_model_topology=False):
        paths = _mask_artifacts(masks)
        versions = {role: file_version(path) for role, path in paths.items()}
        validation = validate_standard_output(context, masks, entry.get('validation') if inherited else None,
            require_model_topology=require_model_topology)
        # Bind a successful validation to the files in this task's published manifest.
        checked.append((validation, paths, versions))
        return {**entry, 'validation': validation}

    def report(stage):
        context.progress(stage)
        if progress is not None:
            progress(0, stage)
    if phase == 'segmentation':
        ranges = providers['localization'].locate(context)
        report('分割前列腺')
        source = providers['segmentation'].segment(context, ranges)
        report('校验分割输出')
        result = {'ranges': asdict(ranges),
            'segmentation': check_masks(source, asdict(source), require_model_topology=True)}
    else:
        ranges = RangeSelection(**previous['ranges'])
        def restore(value):
            return MaskSet(value['series_id'], value['kind'], context.storage_root / value['image'],
                           {z: context.storage_root / path for z, path in value['masks'].items()}, value.get('metadata', {}))
        result = {key: previous[key] for key in ['ranges', 'segmentation', 'alignment'] if key in previous}
        if phase == 'alignment':
            ranges = alignment_ranges(context, previous)
            result['ranges'] = asdict(ranges)
            report('CPU 跨模态配准')
            source = restore(previous['segmentation'])
            result['segmentation'] = check_masks(source, previous['segmentation'], inherited=True)
            aligned = providers['alignment'].align(context, ranges, source)
            if {m.kind for m in aligned} != set(context.volumes) or len(aligned) != len(context.volumes):
                raise ValueError('对齐结果未覆盖全部输入模态')
            report('校验各模态对齐结果')
            result['alignment'] = [check_masks(masks, asdict(masks)) for masks in aligned]
        elif phase == 'prediction':
            report('校验预测输入')
            aligned = [restore(m) for m in previous['alignment']]
            result['alignment'] = [check_masks(masks, entry, inherited=True)
                                   for masks, entry in zip(aligned, previous['alignment'])]
            context.validated_masks = aligned
            report('CPU 影像组学特征提取与风险预测')
            result['prediction'] = providers['prediction'].predict(context, aligned)
        else:
            raise ValueError('未知分析阶段')
    for name in ['.nnunet-workspace', '.dicom', '.model-inputs', '.feature-input']:
        path = (context.root / name).resolve()
        if not path.is_relative_to(context.root.resolve()):
            raise ValueError('临时目录超出当前分析工作区')
        if path.is_dir():
            shutil.rmtree(path)
    review_status = 'not_required' if phase == 'prediction' else 'pending'
    report('建立结果清单')
    if not stage_rel or context.job_root is None:
        raise AnalysisError('分析流程缺少阶段目录信息')
    final_relative = _final_relative_mapper(context, stage_rel)
    # 累积式产物索引：本次阶段输出 + 流程共享输入 + 已发布的前序阶段产物。
    artifacts = _job_artifact_index(context, stage_rel, previous)
    checksums = {item['path']: item['sha256'] for item in artifacts}
    for validation, paths, versions in checked:
        if any(file_version(path) != versions[role] for role, path in paths.items()):
            raise AnalysisError('结果文件在校验后发生变化，请重新执行分析')
        validation['artifact_sha256'] = {
            role: checksums[final_relative(path)]
            for role, path in paths.items()
        }
    # 路径统一映射为最终 JOB 布局相对路径；JOB 级 manifest 由任务层发布后写入。
    result = _relative_result({**result, 'phase': phase, 'review_status': review_status,
        'artifacts': artifacts}, final_relative)
    return result
