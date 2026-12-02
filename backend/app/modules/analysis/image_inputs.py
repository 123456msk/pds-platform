"""Image-format adapter. Algorithms consume LPS grids and explicit intensity spaces."""
from dataclasses import dataclass
from itertools import product
import math
import nibabel as nib
import numpy as np
import SimpleITK as sitk
from app.modules.imaging.parsing import extract_dicom_zip
from .contracts import AnalysisError, PipelineContext, RangeSelection
from .geometry import same_grid, spatial_image


@dataclass(frozen=True)
class ImageInput:
    image: sitk.Image
    intensity_space: str
    source_format: str
    provenance: dict


def result_display_intensity(job, item: dict) -> dict:
    """Use the calibration recorded when the displayed CT artifact was created."""
    metadata = item.get('metadata') or {}
    space = metadata.get('intensity_space')
    if item.get('kind') != 'ct' or space not in (None, 'unknown', 'ct_raw'):
        return {'space': space or 'unknown'}
    provenance = metadata.get('input_provenance') or {}
    snapshot = (job.input_snapshot or {}).get('series', {}).get('ct') or {}
    if snapshot.get('series_id') != item.get('series_id'):
        snapshot = {}
    if provenance.get('source_format') == 'dicom' or snapshot.get('archive_path'):
        return {'space': 'ct_hu'}
    settings = provenance.get('intensity') or (snapshot.get('model_input_metadata') or {}).get('intensity') or {}
    return {**settings, 'space': space if space == 'ct_raw' else settings.get('space', 'unknown')}


def load_input(context: PipelineContext, kind: str, target_space: str | None = None) -> ImageInput:
    volume = context.volumes[kind]
    if kind == 'pet':
        shape = nib.load(volume.image).shape
        if len(shape) != 3 and not (len(shape) == 4 and shape[3] == 1):
            raise AnalysisError('当前 PET 模型仅支持单个三维体积，请先明确选择 PET 时相后再分析')
    image = spatial_image(volume.image)
    settings = volume.metadata.get('model_input_metadata', {}).get('intensity', {})
    source_format = 'dicom' if volume.archive else 'nifti'
    metadata = volume.metadata.get('model_input_metadata', {})
    provenance = {'source_format': source_format, 'coordinate_system': 'LPS_mm', 'intensity': settings,
                  'grid_id': metadata.get('geometry', {}).get('grid_id'), 'reference_id': metadata.get('reference_id', '')}
    if kind == 't2w':
        return ImageInput(image, 'mr_signal', source_format, provenance)
    if volume.archive:
        if kind == 'ct':
            return ImageInput(image, 'ct_hu', source_format, provenance)
        if target_space != 'pet_raw':
            units = metadata.get('dicom_intensity', {}).get('units', [])
            space = 'pet_bqml' if units == ['BQML'] else 'pet_rescaled'
            provenance.update(units=units, rescale_applied_once=True)
            if target_space == 'pet_suvbw':
                from .pet_intensity import to_suvbw
                image, details = to_suvbw(image, metadata)
                provenance.update(details); space = target_space
            return ImageInput(image, space, source_format, provenance)
        # The legacy provider explicitly requests stored pixels. This is a
        # versioned compatibility convention, not an inferred SUV conversion.
        from app.modules.imaging.standardizer import StandardizationError
        from app.modules.imaging.standardizer.dicom import standardize_dicom
        records = extract_dicom_zip(volume.archive, context.root / '.dicom' / kind)
        raw_path = context.root / '.model-inputs' / 'pet-stored.nii.gz'
        try:
            conversion = standardize_dicom([record.source_path for record in records], raw_path,
                overwrite=True, intensity_mode='stored', checkpoint=context.checkpoint)
        except StandardizationError as error:
            raise AnalysisError(f'PET 原始像素恢复失败：{error}') from error
        if len(conversion['standard_shape']) != 3:
            raise AnalysisError('当前 PET 模型仅支持单个三维体积，原始 DICOM 包含多个时相')
        raw = spatial_image(raw_path)
        if not same_grid(raw, image):
            raise AnalysisError('PET 原始数据标准化后与模型输入的空间网格不一致')
        return ImageInput(raw, 'pet_raw', source_format, {**provenance, 'rescale_applied': False,
            'intensity_source': 'dicom_stored_pixels', 'dicom_intensity': conversion['dicom_intensity'],
            'standardization_contract': conversion['contract_version'],
            'source_sha256': conversion['source_sha256'], 'stored_volume_sha256': conversion['output_sha256'],
            'orientation': 'LPI', 'orientation_interpolation': 'none'})
    space = settings.get('space', 'unknown')
    slope, intercept = settings.get('slope', 1), settings.get('intercept', 0)
    if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in (slope, intercept)) or slope <= 0:
        raise AnalysisError(f'{kind.upper()} 强度换算参数无效')
    if kind == 'ct':
        if space == 'ct_raw':
            image = sitk.Cast(image, sitk.sitkFloat64) * slope + intercept
        elif space != 'ct_hu':
            raise AnalysisError('请在序列核查中设置 CT NIfTI 的强度单位及换算参数')
        space = 'ct_hu'
    elif kind == 'pet' and space == 'pet_scaled' and target_space == 'pet_raw':
        image = (sitk.Cast(image, sitk.sitkFloat64) - intercept) / slope
        space = 'pet_raw'
    elif kind == 'pet' and target_space and space != target_space:
        raise AnalysisError(f'当前模型要求 {target_space}，该 PET 声明为 {space}，不能推测或重复换算强度')
    if kind == 'pet' and space not in {'pet_raw', 'pet_scaled', 'pet_bqml', 'pet_suvbw'}:
        raise AnalysisError('请先明确 PET NIfTI 的强度单位，不能从文件名或色表推断')
    return ImageInput(image, space, source_format, provenance)


def axial_crop(image: sitk.Image, selected: tuple[int, int], axis: int = 2) -> sitk.Image:
    """Ranges refer to the uploaded grid; reorder flips only after cropping."""
    if abs(np.asarray(image.GetDirection()).reshape(3, 3)[2, axis]) < .9:
        raise AnalysisError('当前股骨头模型要求轴向切片，请使用轴向重建影像后重新填写范围')
    from app.modules.imaging.spatial import native_crop
    return sitk.DICOMOrient(native_crop(image, selected, axis), 'LPS')


def pet_range_for_ct(ct: sitk.Image, pet: sitk.Image, selected: tuple[int, int], ct_axis=2, pet_axis=2, ct_to_pet=None) -> tuple[int, int]:
    """Find PET coverage in physical coordinates, including reversed slice order."""
    if not 0 <= selected[0] <= selected[1] < ct.GetSize()[ct_axis]:
        raise AnalysisError('CT 范围超出当前影像切片数量，请重新查看影像并设置范围')
    bounds = [(-.5, count-.5) for count in ct.GetSize()]
    bounds[ct_axis] = (selected[0]-.5, selected[1]+.5)
    corners = [ct.TransformContinuousIndexToPhysicalPoint(tuple(float(v) for v in xyz)) for xyz in product(*bounds)]
    if ct_to_pet is not None:
        corners = [ct_to_pet.TransformPoint(point) for point in corners]
    indices = np.asarray([pet.TransformPhysicalPointToContinuousIndex(point) for point in corners])
    for axis in range(3):
        if indices[:, axis].max() <= -.5 or indices[:, axis].min() >= pet.GetSize()[axis]-.5:
            raise AnalysisError('CT 选定范围与 PET 的空间坐标不重叠，请核对来源与范围')
    first = max(0, math.floor(float(indices[:, pet_axis].min()) + .5 + 1e-6))
    last = min(pet.GetSize()[pet_axis]-1, math.ceil(float(indices[:, pet_axis].max()) - .5 - 1e-6))
    if first > last:
        raise AnalysisError('CT 范围内没有可用的 PET 切片')
    return first, last


def shared_reference(context: PipelineContext, first: str, second: str) -> bool:
    identifiers = [context.volumes[kind].metadata.get('model_input_metadata', {}).get('reference_id') for kind in (first, second)]
    return bool(identifiers[0] and identifiers[0] == identifiers[1])


def alignment_ranges(context: PipelineContext, previous: dict) -> RangeSelection:
    """Both physician ranges apply only to alignment of the full-volume masks."""
    inherited = previous['ranges']
    requested_mri = context.request.get('mri_range')
    requested_ct = context.request.get('ct_range')
    if requested_mri is None or requested_ct is None:
        raise AnalysisError('请明确选择本次 MRI 和 CT 的对齐范围')
    from app.modules.imaging.spatial import validate_range
    geometries = {kind: context.volumes[kind].metadata['model_input_metadata']['geometry'] for kind in ['t2w', 'ct', 'pet']}
    for kind, selection in [('t2w', requested_mri), ('ct', requested_ct)]:
        validate_range(selection, geometries[kind])
    mri = tuple(requested_mri[key] for key in ('start', 'end'))
    ct = tuple(requested_ct[key] for key in ('start', 'end'))
    ct_image, pet_image = (spatial_image(context.volumes[kind].image) for kind in ('ct', 'pet'))
    axes = {kind: geometries[kind]['anatomical_axes']['axial']['axis'] for kind in geometries}
    pet = pet_range_for_ct(ct_image, pet_image, ct, ct_axis=axes['ct'], pet_axis=axes['pet']) if shared_reference(context, 'ct', 'pet') else (0, pet_image.GetSize()[axes['pet']] - 1)
    provenance = {**inherited.get('provenance', {}), 'index_base': 0, 'end_inclusive': True,
                  'native_axes': axes, 'purpose': 'alignment_only',
                  'mri_range_source': 'alignment_request', 'ct_range_source': 'alignment_request',
                  'range_geometry': context.request.get('range_geometry', {}),
                  'pet_range_method': 'physical_ct_coverage_on_pet_grid' if shared_reference(context, 'ct', 'pet') else 'pending_registration'}
    return RangeSelection(mri, ct, pet, provenance)
