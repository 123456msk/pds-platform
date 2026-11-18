"""Orchestration contains no concrete model calls or HTTP/database operations."""
import shutil
from dataclasses import asdict
from .artifacts import artifact_index, relative_values, write_json
from .contracts import PipelineContext
from .geometry import validate_masks
from .image_inputs import alignment_ranges


def validate_standard_output(context, masks):
    """All providers publish masks on the exact standard input lattice."""
    from .contracts import AnalysisError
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
        from .artifacts import sha256
        if sha256(masks.image) != sha256(source.image):
            raise AnalysisError('模型结果影像必须保留标准输入的原始强度与内容')
    validation = validate_masks(masks)
    validation.update(standard_grid_id=expected['grid_id'], head_to_foot=expected['head_to_foot'])
    return validation


def run_phase(context, providers, phase, previous=None, progress=None):
    """Publish one immutable analysis stage."""
    from .contracts import MaskSet, RangeSelection
    previous = previous or {}
    def report(stage):
        context.progress(stage)
        if progress is not None:
            progress(0, stage)
    if phase == 'segmentation':
        ranges = providers['localization'].locate(context)
        report('分割前列腺')
        source = providers['segmentation'].segment(context, ranges)
        report('校验分割输出')
        result = {'ranges': asdict(ranges), 'segmentation': {**asdict(source), 'validation': validate_standard_output(context, source)}}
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
            validate_standard_output(context, source)
            aligned = providers['alignment'].align(context, ranges, source)
            if {m.kind for m in aligned} != set(context.volumes) or len(aligned) != len(context.volumes):
                raise ValueError('对齐结果未覆盖全部输入模态')
            report('校验各模态对齐结果')
            result['alignment'] = [{**asdict(m), 'validation': validate_standard_output(context, m)} for m in aligned]
        elif phase == 'prediction':
            report('校验预测输入')
            aligned = [restore(m) for m in previous['alignment']]
            for masks in aligned:
                validate_standard_output(context, masks)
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
    result = relative_values({**result, 'phase': phase, 'review_status': review_status}, context.root)
    report('建立结果清单')
    result['artifacts'] = artifact_index(context.root)
    write_json(context.root / 'manifest.json', result)
    return result
