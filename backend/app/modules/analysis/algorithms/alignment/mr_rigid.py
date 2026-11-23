"""T2W masks onto native DWI/ADC grids using 3D rigid mutual-information registration."""
import math
from itertools import product
import numpy as np
import SimpleITK as sitk
from app.modules.analysis.contracts import AnalysisError, MaskSet, PipelineContext, RangeSelection, ZONES, mask_filename
from app.modules.analysis.geometry import spatial_image, write_image, same_grid
from app.modules.analysis.image_inputs import shared_reference
from app.modules.imaging.spatial import native_crop
from .transforms import transform_matrix, spatial_link


def registration_volume(context: PipelineContext, kind: str) -> tuple[sitk.Image, dict]:
    source = context.volumes[kind]
    import nibabel as nib
    header = nib.load(str(source.image))
    if header.ndim == 3:
        image = spatial_image(source.image)
        return image, {'registration_volume_index': 0, 'volume_count': 1}
    if kind != 'dwi' or header.ndim != 4:
        raise AnalysisError(f'{kind.upper()} 仅支持 3D；DWI 可使用已核验的 4D 空间网格')
    selected = context.request.get('dwi_registration_volume')
    volumes = source.metadata.get('model_input_metadata', {}).get('volumes', [])
    if selected is None:
        known = [v for v in volumes if isinstance(v.get('index'), int) and isinstance(v.get('b_value_s_per_mm2'), (float, int))]
        if len(known) != header.shape[3]:
            raise AnalysisError('4D DWI 缺少完整 b 值信息，请明确选择配准影像组')
        selected = min(known, key=lambda v: v['b_value_s_per_mm2'])['index']
    reference = spatial_image(source.image, selected)
    return reference, {'registration_volume_index': selected, 'volume_count': header.shape[3],
        'b_value_s_per_mm2': next((v.get('b_value_s_per_mm2') for v in volumes if v.get('index') == selected), None),
        'mask_applies_to': 'all_volumes_on_shared_spatial_grid', 'per_volume_motion_correction': False}


def registration_preview(image: sitk.Image, maximum=128) -> sitk.Image:
    size = np.asarray(image.GetSize())
    # Bound each axis independently. Applying one downsample factor to all axes
    # would collapse a high-resolution 640x640x25 MRI to only five z planes.
    target = np.maximum(2, np.minimum(size, maximum))
    spacing = np.asarray(image.GetSpacing()) * (size - 1) / (target - 1)
    if np.any(size < 2) or np.any(spacing <= 0):
        raise AnalysisError('配准需要至少两层的三维体积')
    preview = sitk.Resample(image, target.tolist(), sitk.Transform(3, sitk.sitkIdentity), sitk.sitkLinear,
        image.GetOrigin(), spacing.tolist(), image.GetDirection(), 0, sitk.sitkFloat32)
    values = sitk.GetArrayFromImage(preview)
    if not np.isfinite(values).all() or np.ptp(values) == 0:
        raise AnalysisError('配准输入包含非有限数值或常量影像')
    low, high = np.percentile(values, [.5, 99.5])
    if high <= low:
        low, high = float(values.min()), float(values.max())
    values = np.clip((values - low) / max(high-low, 1e-12), 0, 1).astype(np.float32)
    normalized = sitk.GetImageFromArray(values)
    normalized.CopyInformation(preview)
    return normalized


def _metric(fixed, moving, transform):
    evaluator = sitk.ImageRegistrationMethod()
    evaluator.SetNumberOfThreads(1)
    evaluator.SetMetricAsMattesMutualInformation(50)
    evaluator.SetInterpolator(sitk.sitkLinear)
    evaluator.SetInitialTransform(transform)
    return float(evaluator.MetricEvaluate(fixed, moving))


def _overlap(fixed, moving, transform):
    inside = 0
    samples = list(product(*(np.linspace(0, count-1, 7).tolist() for count in fixed.GetSize())))
    for index in samples:
        point = transform.TransformPoint(fixed.TransformContinuousIndexToPhysicalPoint(index))
        mapped = moving.TransformPhysicalPointToContinuousIndex(point)
        inside += all(-.5 <= value < count-.5 for value, count in zip(mapped, moving.GetSize()))
    return inside / len(samples)


def register(fixed: sitk.Image, moving: sitk.Image, checkpoint=lambda: None, *, verified_shared_frame=False):
    """Estimate fixed-LPS -> moving-LPS; preview changes never alter output intensities."""
    checkpoint()
    fixed = registration_preview(fixed)
    moving = registration_preview(moving)
    initial = sitk.Euler3DTransform(sitk.CenteredTransformInitializer(fixed, moving,
        sitk.Euler3DTransform(), sitk.CenteredTransformInitializerFilter.GEOMETRY))
    if verified_shared_frame:
        initial.SetTranslation([0., 0., 0.])
    method = sitk.ImageRegistrationMethod()
    method.SetNumberOfThreads(1)
    method.SetMetricAsMattesMutualInformation(50)
    method.SetMetricSamplingStrategy(method.RANDOM)
    method.SetMetricSamplingPercentage(0.2, 42)
    method.SetInterpolator(sitk.sitkLinear)
    method.SetOptimizerAsRegularStepGradientDescent(learningRate=1.0, minStep=0.001, numberOfIterations=150,
        gradientMagnitudeTolerance=1e-6)
    method.SetOptimizerScalesFromPhysicalShift()
    factors = [factor for factor in [4, 2, 1] if min(fixed.GetSize()) // factor >= 4 and min(moving.GetSize()) // factor >= 4]
    if not factors:
        raise AnalysisError('配准空间切片数过少')
    method.SetShrinkFactorsPerLevel(factors)
    method.SetSmoothingSigmasPerLevel([float(factor - 1) / 2 for factor in factors])
    method.SmoothingSigmasAreSpecifiedInPhysicalUnitsOn()
    method.SetInitialTransform(initial, inPlace=False)
    method.AddCommand(sitk.sitkIterationEvent, checkpoint)
    try:
        transform = method.Execute(fixed, moving)
    except RuntimeError as error:
        checkpoint()
        raise AnalysisError(f'三维配准未收敛：{error}') from error
    if not math.isfinite(method.GetMetricValue()):
        raise AnalysisError('三维配准未得到有限的互信息指标')
    checkpoint()
    try:
        initial_metric, final_metric = _metric(fixed, moving, initial), _metric(fixed, moving, transform)
    except RuntimeError as error:
        raise AnalysisError('配准后的影像没有足够空间交集') from error
    overlap = _overlap(fixed, moving, transform)
    candidate_metric, candidate_overlap, accepted = final_metric, overlap, True
    if not math.isfinite(final_metric) or final_metric > initial_metric + max(1e-4, abs(initial_metric)*.01) or overlap < .25:
        initial_overlap = _overlap(fixed, moving, initial)
        if verified_shared_frame and math.isfinite(initial_metric) and initial_overlap >= .25:
            # The DICOM frame already establishes a spatial relationship. Do not
            # replace that evidence with a registration that made it worse.
            transform, final_metric, overlap, accepted = initial, initial_metric, initial_overlap, False
        else:
            raise AnalysisError('三维配准质量检查未通过，请核对扫描覆盖范围或更换配准模型')
    transform_matrix(transform)  # Reject a future non-linear transform unless its field is explicitly supported.
    return transform, {'metric': 'MattesMutualInformation', 'metric_value': method.GetMetricValue(),
        'initial_validation_metric': initial_metric, 'final_validation_metric': final_metric,
        'fixed_grid_overlap_fraction': overlap, 'quality_checks_passed': True,
        'registration_accepted': accepted, 'verified_shared_frame': verified_shared_frame,
        'selection_reason': 'mutual_information_registration' if accepted else 'verified_frame_retained_after_rejected_registration',
        'candidate_validation_metric': candidate_metric, 'candidate_overlap_fraction': candidate_overlap,
        'registration_preview_sizes': {'fixed': list(fixed.GetSize()), 'moving': list(moving.GetSize())},
        'registration_intensity_processing': 'percentile_clipping_for_registration_only',
        'stop_condition': method.GetOptimizerStopConditionDescription(), 'sampling_seed': 42,
        'transform_direction': 'fixed_LPS_to_moving_LPS', 'mask_interpolator': 'nearest_neighbor'}


def align_mr(context: PipelineContext, source: MaskSet, kind: str, reference_id: str, mri_to_reference: np.ndarray,
             ranges: RangeSelection) -> MaskSet:
    fixed, selection = registration_volume(context, kind)
    moving = spatial_image(source.image)
    transform, diagnostics = register(fixed, moving, context.checkpoint,
        verified_shared_frame=shared_reference(context, 't2w', kind))
    results_dir = context.root / 'results'
    results_dir.mkdir(parents=True, exist_ok=True)
    transform_file = results_dir / f'{kind}_target_to_t2w.tfm'
    sitk.WriteTransform(transform, str(transform_file))
    masks = {}
    full_mask_projection = bool(source.metadata.get('manual_revision'))
    source_axis = ranges.provenance['native_axes']['t2w']
    source_extent = (0, moving.GetSize()[source_axis] - 1) if full_mask_projection else ranges.mri
    for zone in ZONES:
        image = spatial_image(source.masks[zone])
        if not same_grid(image, moving):
            raise AnalysisError(f'{kind.upper()} 配准前的 MRI 标注与参考影像网格不一致')
        if not full_mask_projection:
            image = native_crop(image, source_extent, source_axis)
        mapped = sitk.Resample(image, fixed, transform, sitk.sitkNearestNeighbor, 0, sitk.sitkUInt8)
        masks[zone] = write_image(mapped, results_dir / mask_filename(kind, zone))
    # Keep the complete original 4D DWI. The masks are spatial 3D volumes.
    to_reference = mri_to_reference @ transform_matrix(transform)
    method = 'target_to_t2w_rigid_then_t2w_to_ct' if diagnostics['registration_accepted'] else 'verified_target_t2w_frame_then_t2w_to_ct'
    link = spatial_link(reference_id, to_reference, method,
        context.volumes[kind].metadata.get('model_input_metadata', {}).get('reference_id', ''))
    return MaskSet(context.volumes[kind].series_id, kind, context.volumes[kind].image, masks,
        {**selection, **diagnostics, **link, 'transform_file': str(transform_file),
         'spatial_contract': 'canonical-lpi-mm-v3', 'mask_output_grid': 'full_standard_image',
         'intensity_space': 'mr_signal',
         'registration_context': 'full_native_volumes',
         'mask_scope': 'full_edited_mri_mask' if full_mask_projection else 'selected_mri_range',
         'mask_source_range': {'start': source_extent[0], 'end': source_extent[1], 'axis': source_axis}})
