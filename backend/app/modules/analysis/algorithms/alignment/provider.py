"""Replaceable landmark alignment with explicit native-grid/world transforms."""
from dataclasses import asdict
from uuid import uuid4
import numpy as np
import SimpleITK as sitk
from app.modules.analysis.artifacts import write_json
from app.modules.analysis.contracts import AnalysisError, MaskSet, PipelineContext, RangeSelection, ZONES, FILE_PREFIX, mask_filename
from app.modules.analysis.geometry import spatial_image, write_image, same_grid, expand_mask
from app.modules.analysis.image_inputs import load_input, axial_crop, pet_range_for_ct, shared_reference
from app.modules.imaging.spatial import native_crop
from . import legacy_geometry as legacy
from .mr_rigid import align_mr, register
from .transforms import affine_transform, landmark_world_transform, resample_mask, spatial_link, transform_matrix


def _grid(image):
    return {'size': list(image.GetSize()), 'spacing_mm': list(image.GetSpacing()),
        'origin_lps': list(image.GetOrigin()), 'direction_lps': list(image.GetDirection())}


def _reference(context, kind):
    return context.volumes[kind].metadata.get('model_input_metadata', {}).get('reference_id', '')


class LandmarkAndMrAlignment:
    def align(self, context: PipelineContext, ranges: RangeSelection, source: MaskSet) -> list[MaskSet]:
        diagnostics = {'status': 'running', 'stage': 'load_inputs', 'ranges': asdict(ranges),
            'range_convention': 'native_grid_zero_based_axis_closed_interval', 'mri': {}, 'ct': {}}
        try:
            return self._align(context, ranges, source, diagnostics)
        except Exception as error:
            diagnostics.update(status='failed', error=str(error))
            write_json(context.root / 'results' / 'diagnostics.json', diagnostics)
            raise

    def _align(self, context: PipelineContext, ranges: RangeSelection, source: MaskSet, diagnostics: dict) -> list[MaskSet]:
        axes = ranges.provenance.get('native_axes', {'t2w': 2, 'ct': 2, 'pet': 2})
        # Detector orientation is separate from the native output image grids.
        inputs = {kind: load_input(context, kind) for kind in ['t2w', 'ct']}
        mri_native = spatial_image(source.image)
        if not same_grid(mri_native, inputs['t2w'].image):
            raise AnalysisError('已确认分割结果与当前 MRI 原始网格不一致，请重新分割')
        mri_detector = axial_crop(mri_native, ranges.mri, axes['t2w'])
        ct_detector = axial_crop(inputs['ct'].image, ranges.ct, axes['ct'])
        images = {'t2w': native_crop(mri_native, ranges.mri, axes['t2w']),
            'ct': native_crop(inputs['ct'].image, ranges.ct, axes['ct'])}
        diagnostics['inputs'] = {kind: {'grid': _grid(value.image), 'intensity_space': value.intensity_space,
            'source_format': value.source_format} for kind, value in inputs.items()}
        diagnostics['mri'].update(crop_grid=_grid(images['t2w']), detector_grid=_grid(mri_detector))
        diagnostics['ct'].update(crop_grid=_grid(images['ct']), detector_grid=_grid(ct_detector))
        diagnostics['stage'] = 'mri_landmarks'
        context.progress('CPU：MRI 解剖标志定位')
        try:
            centers_mri = legacy._detect_mri_centers(mri_detector, context.checkpoint, diagnostics['mri'])
        except AnalysisError as error:
            raise AnalysisError(f'MRI 所选范围：{error}') from error
        diagnostics['stage'] = 'ct_landmarks'
        context.progress('CPU：CT 解剖标志定位')
        try:
            centers_ct = legacy._detect_ct_centers(ct_detector, context.checkpoint, diagnostics['ct'])
        except AnalysisError as error:
            raise AnalysisError(f'CT 所选范围：{error}') from error
        finally:
            descriptor = context.volumes['ct'].metadata.get('model_input_metadata', {}).get('geometry', {}).get('anatomical_axes', {}).get('axial', {})
            for detail in diagnostics['ct'].get('slices', []):
                point = ct_detector.TransformIndexToPhysicalPoint((0, 0, detail['crop_index']))
                index = inputs['ct'].image.TransformPhysicalPointToIndex(point)[axes['ct']]
                display = inputs['ct'].image.GetSize()[axes['ct']] - index if descriptor.get('reverse') else index + 1
                detail.update(native_axis=axes['ct'], native_slice_index=index, display_slice=display)

        matrix = legacy._similarity_transform(centers_mri, centers_ct)
        mri_to_ct = landmark_world_transform(mri_detector, ct_detector, matrix)
        reference_id = _reference(context, 'ct') or f'registration:{uuid4().hex}'
        transform_dir = context.root / 'results' / 'transforms'
        results_dir = context.root / 'results'
        transform_dir.mkdir(parents=True, exist_ok=True)
        sitk.WriteTransform(affine_transform(mri_to_ct), str(transform_dir / 't2w_to_ct.tfm'))

        # PET is decoded only after anatomical landmark checks succeed.
        diagnostics['stage'] = 'pet_input'
        context.progress('CPU：CT / PET 空间配准')
        inputs['pet'] = load_input(context, 'pet')
        diagnostics['inputs']['pet'] = {'grid': _grid(inputs['pet'].image),
            'intensity_space': inputs['pet'].intensity_space, 'source_format': inputs['pet'].source_format}
        if shared_reference(context, 'ct', 'pet'):
            ct_to_pet = sitk.Transform(3, sitk.sitkIdentity)
            pet_diagnostics = {'method': 'verified_shared_reference', 'shared_reference_id': _reference(context, 'ct')}
        else:
            diagnostics['stage'] = 'ct_pet_rigid_registration'
            # LPS axes alone do not establish a common physical frame.
            ct_to_pet, pet_diagnostics = register(inputs['ct'].image, inputs['pet'].image, context.checkpoint)
            pet_diagnostics['method'] = '3d_rigid_mutual_information'
        ct_to_pet_matrix = transform_matrix(ct_to_pet)
        sitk.WriteTransform(ct_to_pet, str(transform_dir / 'ct_to_pet.tfm'))
        pet_range = pet_range_for_ct(inputs['ct'].image, inputs['pet'].image, ranges.ct,
            ct_axis=axes['ct'], pet_axis=axes['pet'], ct_to_pet=ct_to_pet)
        images['pet'] = native_crop(inputs['pet'].image, pet_range, axes['pet'])
        full_images = {kind: inputs[kind].image for kind in images}
        diagnostics.update(pet_range=list(pet_range), ct_pet_registration=pet_diagnostics, stage='map_masks')

        # Keep reviewed slabs for landmark fitting. Project all edited label
        # voxels onto the existing native grids, including voxels outside those slabs.
        full_mask_projection = bool(source.metadata.get('manual_revision'))
        all_masks = {kind: {} for kind in images}
        for zone in ZONES:
            context.checkpoint()
            full = spatial_image(source.masks[zone])
            if not same_grid(full, mri_native):
                raise AnalysisError(f'{zone.upper()} 分割标注与 MRI 网格不一致')
            if full_mask_projection:
                mri_mask = full
                ct_mask = resample_mask(mri_mask, full_images['ct'], mri_to_ct)
                pet_mask = resample_mask(ct_mask, full_images['pet'], ct_to_pet_matrix)
            else:
                mri_mask = native_crop(full, ranges.mri, axes['t2w'])
                ct_mask = resample_mask(mri_mask, images['ct'], mri_to_ct)
                pet_mask = resample_mask(ct_mask, images['pet'], ct_to_pet_matrix)
            for kind, mask in [('t2w', mri_mask), ('ct', ct_mask), ('pet', pet_mask)]:
                if not full_mask_projection:
                    mask = expand_mask(mask, full_images[kind])
                all_masks[kind][zone] = write_image(mask, results_dir / mask_filename(kind, zone))
        result = []
        to_reference = {'t2w': mri_to_ct, 'ct': np.eye(4), 'pet': np.linalg.inv(ct_to_pet_matrix)}
        methods = {'t2w': 'bilateral_landmarks_and_reviewed_slab_boundaries', 'ct': 'reference_grid',
            'pet': pet_diagnostics['method']}
        for kind, image in images.items():
            context.progress(f'保存 {kind.upper()} 对齐掩膜与空间变换')
            source_settings = context.volumes[kind].metadata.get('model_input_metadata', {})
            stored_space = (inputs[kind].intensity_space if inputs[kind].source_format == 'dicom'
                            else source_settings.get('intensity', {}).get('space', 'unknown'))
            if kind == 't2w':
                stored_space = 'mr_signal'
            metadata = {'method': methods[kind], 'ranges': {**asdict(ranges), 'pet': pet_range},
                'intensity_space': stored_space, 'processing_intensity_space': inputs[kind].intensity_space,
                'input_provenance': inputs[kind].provenance,
                'mask_interpolator': 'nearest_neighbor', 'output_grid': _grid(full_images[kind]),
                'mask_output_grid': 'full_standard_image', 'analysis_crop_grid': _grid(image),
                'mask_scope': 'full_edited_mri_mask' if full_mask_projection else 'selected_mri_range',
                'spatial_contract': 'canonical-lpi-mm-v3',
                'analysis_range': {'start': (ranges.mri if kind == 't2w' else ranges.ct if kind == 'ct' else pet_range)[0],
                    'end': (ranges.mri if kind == 't2w' else ranges.ct if kind == 'ct' else pet_range)[1], 'axis': axes[kind]},
                **spatial_link(reference_id, to_reference[kind], methods[kind], _reference(context, kind))}
            if kind == 'pet':
                metadata['registration'] = pet_diagnostics
            # The viewer and the next model consume exactly the same standard
            # image bytes. Crops belong only to this provider's computation.
            image_path = context.volumes[kind].image
            result.append(MaskSet(context.volumes[kind].series_id, kind, image_path, all_masks[kind], metadata))
        write_json(transform_dir / 'manifest.json', {'mri_to_ct_pixel_affine': matrix.tolist(),
            'mri_to_ct_lps': mri_to_ct.tolist(), 'ct_to_pet_lps': ct_to_pet_matrix.tolist(),
            'mri_femoral_centers': centers_mri, 'ct_femoral_centers': centers_ct,
            'mri_ct_slice_mapping': 'reviewed_slab_voxel_edges_affine',
            'native_axes': axes, 'reference_id': reference_id, 'ct_pet_mapping': pet_diagnostics,
            'coordinate_system': 'LPS_mm'}, context.root)
        for kind in ['dwi', 'adc']:
            if kind in context.volumes:
                context.progress(f'CPU：{kind.upper()} 三维配准')
                context.checkpoint()
                result.append(align_mr(context, source, kind, reference_id, mri_to_ct, ranges))
        return result
