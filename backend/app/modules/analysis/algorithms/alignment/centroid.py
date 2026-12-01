"""Translate the confirmed MRI prostate mask using reviewed physical centroids."""
from dataclasses import asdict, replace
from uuid import uuid4

import numpy as np
import SimpleITK as sitk

from app.modules.analysis.artifacts import write_json
from app.modules.analysis.contracts import AnalysisError, MaskSet, PipelineContext, RangeSelection, ZONES, mask_filename
from app.modules.analysis.geometry import same_grid, spatial_image, write_image
from app.modules.analysis.image_inputs import shared_reference
from app.modules.imaging.spatial import CONTRACT_VERSION, describe_path

from .mr_rigid import align_mr
from .transforms import affine_transform, reference_grid, resample_mask, spatial_link


CENTROID_METHOD = 'prostate_centroid_translation'


def _reference_id(context: PipelineContext, kind: str) -> str:
    return context.volumes[kind].metadata.get('model_input_metadata', {}).get('reference_id', '')


def _intensity_space(context: PipelineContext, kind: str) -> str:
    volume = context.volumes[kind]
    metadata = volume.metadata.get('model_input_metadata', {})
    if volume.archive:
        if kind == 'ct':
            return 'ct_hu'
        units = metadata.get('dicom_intensity', {}).get('units', [])
        return 'pet_bqml' if units == ['BQML'] else 'pet_rescaled'
    return metadata.get('intensity', {}).get('space', 'unknown')


def _centroid(context: PipelineContext, key: str, kind: str, geometry: dict) -> np.ndarray:
    location = context.request.get(key) or {}
    if (location.get('kind') != kind or location.get('series_id') != context.volumes[kind].series_id
            or location.get('grid_id') != geometry['grid_id']):
        raise AnalysisError(f'{kind.upper()} 前列腺定位与当前输入不一致，请重新分割')
    point = np.asarray(location.get('centroid_lps_mm'), dtype=np.float64)
    if point.shape != (3,) or not np.isfinite(point).all():
        raise AnalysisError(f'{kind.upper()} 缺少有效的前列腺物理质心，请核对分割掩膜')
    voxel = np.linalg.solve(np.asarray(geometry['affine_lps']), [*point, 1.])[:3]
    if np.any(voxel < -.5) or np.any(voxel >= np.asarray(geometry['shape']) - .5):
        raise AnalysisError(f'{kind.upper()} 前列腺质心超出影像覆盖范围，请核对分割结果')
    return point


def _ct_to_pet(context: PipelineContext) -> tuple[np.ndarray | None, dict]:
    supplied = context.request.get('ct_to_pet_lps')
    if supplied is not None:
        matrix = np.asarray(supplied, dtype=np.float64)
        affine_transform(matrix)
        return matrix, {'method': 'provided_physical_transform', 'status': 'aligned'}
    if shared_reference(context, 'ct', 'pet'):
        return np.eye(4), {'method': 'verified_shared_reference', 'status': 'aligned',
                           'shared_reference_id': _reference_id(context, 'ct')}
    return None, {'method': 'reference_unverified', 'status': 'reference_unverified',
                  'reason': 'CT 与 PET 缺少共同物理坐标系或已核验的 CT→PET 空间变换'}


def _analysis_range(mask: sitk.Image, axis: int, kind: str) -> dict:
    reduced_axes = tuple(other for other in range(3) if other != 2 - axis)
    occupied = np.flatnonzero(np.any(sitk.GetArrayViewFromImage(mask), axis=reduced_axes))
    if occupied.size == 0:
        raise AnalysisError(f'前列腺全腺掩膜映射后超出 {kind.upper()} 影像覆盖范围，请核对分割位置和影像空间关系')
    return {'axis': axis, 'start': int(occupied[0]), 'end': int(occupied[-1])}


class CentroidProstateAlignment:
    def align(self, context: PipelineContext, ranges: RangeSelection, source: MaskSet) -> list[MaskSet]:
        diagnostics = {'status': 'running', 'method': CENTROID_METHOD, 'coordinate_system': 'LPS_mm'}
        try:
            return self._align(context, ranges, source, diagnostics)
        except Exception as error:
            diagnostics.update(status='failed', error=str(error))
            write_json(context.root / 'results' / 'diagnostics.json', diagnostics)
            raise

    def _align(self, context: PipelineContext, ranges: RangeSelection, source: MaskSet, diagnostics: dict) -> list[MaskSet]:
        geometry = {kind: describe_path(volume.image) for kind, volume in context.volumes.items()}
        if source.kind != 't2w' or source.series_id != context.volumes['t2w'].series_id:
            raise AnalysisError('MRI 分割与当前 MRI 序列不一致，请重新分割')
        mri_center = _centroid(context, 'mri_localization', 't2w', geometry['t2w'])
        ct_center = _centroid(context, 'ct_localization', 'ct', geometry['ct'])
        mri_to_ct = np.eye(4)
        mri_to_ct[:3, 3] = ct_center - mri_center
        ct_to_pet, pet_mapping = _ct_to_pet(context)
        mri_to_pet = ct_to_pet @ mri_to_ct if ct_to_pet is not None else None
        reference_id = _reference_id(context, 'ct') or f'registration:{uuid4().hex}'
        native_axes = {kind: grid['anatomical_axes']['axial']['axis'] for kind, grid in geometry.items()}
        diagnostics.update(reference_id=reference_id, mri_centroid_lps_mm=mri_center.tolist(),
                           ct_centroid_lps_mm=ct_center.tolist(), translation_lps_mm=mri_to_ct[:3, 3].tolist(),
                           ct_pet_mapping=pet_mapping, pet_alignment_status=pet_mapping['status'])

        mri_grid = reference_grid(geometry['t2w'])
        source_masks = {}
        for zone in ZONES:
            context.checkpoint()
            mask = spatial_image(source.masks[zone])
            if not same_grid(mask, mri_grid):
                raise AnalysisError(f'{zone.upper()} 分割标注与当前 MRI 网格不一致')
            source_masks[zone] = mask

        results_dir = context.root / 'results'
        transform_dir = results_dir / 'transforms'
        transform_dir.mkdir(parents=True, exist_ok=True)
        result = [MaskSet(source.series_id, 't2w', context.volumes['t2w'].image, source.masks,
            {'method': CENTROID_METHOD, 'mask_scope': 'full_confirmed_mri_mask',
             'mask_output_grid': 'full_standard_image', 'spatial_contract': CONTRACT_VERSION,
             'intensity_space': 'mr_signal',
             'analysis_range': _analysis_range(source_masks['wg'], native_axes['t2w'], 'MRI'),
             **spatial_link(reference_id, mri_to_ct, CENTROID_METHOD, _reference_id(context, 't2w'))})]

        targets = {'ct': (mri_to_ct, np.eye(4))}
        if ct_to_pet is not None:
            targets['pet'] = (mri_to_pet, np.linalg.inv(ct_to_pet))
        for kind, (mri_to_target, to_reference) in targets.items():
            context.progress(f'CPU：迁移 MRI 掩膜至 {kind.upper()}')
            reference = reference_grid(geometry[kind])
            masks = {}
            for zone, source_mask in source_masks.items():
                context.checkpoint()
                mapped = resample_mask(source_mask, reference, mri_to_target)
                if zone == 'wg':
                    analysis_range = _analysis_range(mapped, native_axes[kind], kind)
                masks[zone] = write_image(mapped, results_dir / mask_filename(kind, zone))
            method = 'reference_grid' if kind == 'ct' else pet_mapping['method']
            metadata = {'method': method, 'mask_scope': 'full_confirmed_mri_mask',
                'mask_source_kind': 't2w', 'mask_source_series_id': source.series_id,
                'mask_output_grid': 'full_standard_image', 'mask_interpolator': 'nearest_neighbor',
                'intensity_space': _intensity_space(context, kind),
                'spatial_contract': CONTRACT_VERSION, 'analysis_range': analysis_range,
                **spatial_link(reference_id, to_reference, method, _reference_id(context, kind))}
            if kind == 'pet':
                metadata['registration'] = pet_mapping
            volume = context.volumes[kind]
            result.append(MaskSet(volume.series_id, kind, volume.image, masks, metadata))

        mri_axis = native_axes['t2w']
        mri_extent = (0, geometry['t2w']['shape'][mri_axis] - 1)
        full_mri_ranges = replace(ranges, mri=mri_extent, provenance={**ranges.provenance, 'native_axes': native_axes})
        for kind in ('dwi', 'adc'):
            if kind not in context.volumes:
                continue
            context.progress(f'CPU：{kind.upper()} 三维配准')
            context.checkpoint()
            aligned = align_mr(context, source, kind, reference_id, mri_to_ct, full_mri_ranges)
            wg = spatial_image(aligned.masks['wg'])
            result.append(replace(aligned, metadata={**aligned.metadata, 'mask_scope': 'full_confirmed_mri_mask',
                'analysis_range': _analysis_range(wg, native_axes[kind], kind)}))

        sitk.WriteTransform(affine_transform(mri_to_ct), str(transform_dir / 't2w_to_ct.tfm'))
        if ct_to_pet is not None:
            sitk.WriteTransform(affine_transform(ct_to_pet), str(transform_dir / 'ct_to_pet.tfm'))
        manifest = {**diagnostics, 'status': 'succeeded', 'native_axes': native_axes,
            'mri_to_ct_lps': mri_to_ct.tolist(), 'ct_to_pet_lps': ct_to_pet.tolist() if ct_to_pet is not None else None,
            'mri_to_pet_lps': mri_to_pet.tolist() if mri_to_pet is not None else None,
            'mask_source': 'confirmed_t2w', 'mask_interpolator': 'nearest_neighbor',
            'input_ranges': asdict(ranges), 'clinical_quality_approved': False}
        write_json(transform_dir / 'manifest.json', manifest)
        write_json(results_dir / 'diagnostics.json', manifest)
        return result
