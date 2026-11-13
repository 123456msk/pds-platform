"""Orchestration contains no concrete model calls or HTTP/database operations."""
import shutil
from dataclasses import asdict
from .artifacts import artifact_index, relative_values, write_json
from .contracts import PipelineContext
from .geometry import validate_masks
from .image_inputs import alignment_ranges


def run_phase(context, providers, phase, previous=None, progress=lambda percent, stage: None):
    """Publish one immutable stage for physician review."""
    from .contracts import MaskSet, RangeSelection
    previous = previous or {}
    if phase == 'segmentation':
        ranges = providers['localization'].locate(context)
        progress(15, '分割前列腺')
        source = providers['segmentation'].segment(context, ranges)
        result = {'ranges': asdict(ranges), 'segmentation': {**asdict(source), 'validation': validate_masks(source)}}
    else:
        ranges = RangeSelection(**previous['ranges'])
        def restore(value):
            return MaskSet(value['series_id'], value['kind'], context.root / value['image'],
                           {z: context.root / path for z, path in value['masks'].items()}, value.get('metadata', {}))
        result = {key: previous[key] for key in ['ranges', 'segmentation', 'alignment'] if key in previous}
        if phase == 'alignment':
            ranges = alignment_ranges(context, previous)
            result['ranges'] = asdict(ranges)
            progress(15, '跨模态对齐')
            source = restore(previous['segmentation'])
            validate_masks(source)
            aligned = providers['alignment'].align(context, ranges, source)
            if {m.kind for m in aligned} != set(context.volumes) or len(aligned) != len(context.volumes):
                raise ValueError('对齐结果未覆盖全部输入模态')
            result['alignment'] = [{**asdict(m), 'validation': validate_masks(m)} for m in aligned]
        elif phase == 'prediction':
            progress(15, '风险预测')
            aligned = [restore(m) for m in previous['alignment']]
            for masks in aligned:
                validate_masks(masks)
            result['prediction'] = providers['prediction'].predict(context, aligned)
        else:
            raise ValueError('未知分析阶段')
    for name in ['.nnunet-workspace', '.dicom', '.model-inputs', 'prediction/.feature-input']:
        path = (context.root / name).resolve()
        if not path.is_relative_to(context.root.resolve()):
            raise ValueError('临时目录超出当前分析工作区')
        if path.is_dir():
            shutil.rmtree(path)
    result = relative_values({**result, 'phase': phase, 'review_status': 'pending'}, context.root)
    result['artifacts'] = artifact_index(context.root)
    write_json(context.root / 'manifest.json', result)
    return result
