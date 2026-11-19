"""Orchestration contains no concrete model calls or HTTP/database operations."""
import shutil
from dataclasses import asdict
from .artifacts import artifact_index, current_cached_digest, file_version, relative_values, sha256, write_json
from .contracts import AnalysisError, ZONES
from .geometry import validate_masks
from .image_inputs import alignment_ranges


ANALYSIS_MASK_VALIDATION_VERSION = 1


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


def validate_standard_output(context, masks, inherited=None):
    """Validate the output lattice, reusing voxel checks only for identical files."""
    expected = _standard_grid(context, masks)
    if (inherited and inherited.get('analysis_mask_validation_version') == ANALYSIS_MASK_VALIDATION_VERSION
            and inherited.get('standard_grid_id') == expected['grid_id'] and set(masks.masks) == set(ZONES)):
        digests = {role: current_cached_digest(path, context.verified_artifacts)
                   for role, path in _mask_artifacts(masks).items()}
        if all(digests.values()) and digests == inherited.get('artifact_sha256'):
            return dict(inherited)
    validation = validate_masks(masks)
    validation.update(standard_grid_id=expected['grid_id'], head_to_foot=expected['head_to_foot'],
        analysis_mask_validation_version=ANALYSIS_MASK_VALIDATION_VERSION)
    return validation


def run_phase(context, providers, phase, previous=None, progress=None):
    """Publish one immutable analysis stage."""
    from .contracts import MaskSet, RangeSelection
    previous = previous or {}
    checked = []

    def check_masks(masks, entry, *, inherited=False):
        paths = _mask_artifacts(masks)
        versions = {role: file_version(path) for role, path in paths.items()}
        validation = validate_standard_output(context, masks, entry.get('validation') if inherited else None)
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
        result = {'ranges': asdict(ranges), 'segmentation': check_masks(source, asdict(source))}
    else:
        ranges = RangeSelection(**previous['ranges'])
        def restore(value):
            return MaskSet(value['series_id'], value['kind'], context.root / value['image'],
                           {z: context.root / path for z, path in value['masks'].items()}, value.get('metadata', {}))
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
    for name in ['.nnunet-workspace', '.dicom', '.model-inputs', 'prediction/.feature-input']:
        path = (context.root / name).resolve()
        if not path.is_relative_to(context.root.resolve()):
            raise ValueError('临时目录超出当前分析工作区')
        if path.is_dir():
            shutil.rmtree(path)
    review_status = 'not_required' if phase == 'prediction' else 'pending'
    report('建立结果清单')
    artifacts = artifact_index(context.root, context.verified_artifacts)
    checksums = {item['path']: item['sha256'] for item in artifacts}
    for validation, paths, versions in checked:
        if any(file_version(path) != versions[role] for role, path in paths.items()):
            raise AnalysisError('结果文件在校验后发生变化，请重新执行分析')
        validation['artifact_sha256'] = {
            role: checksums[path.resolve().relative_to(context.root.resolve()).as_posix()]
            for role, path in paths.items()
        }
    result = relative_values({**result, 'phase': phase, 'review_status': review_status, 'artifacts': artifacts}, context.root)
    write_json(context.root / 'manifest.json', result)
    return result
