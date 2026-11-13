"""Manual ranges today; a detection model can implement the same locate method."""
from app.modules.analysis.contracts import AnalysisError, PipelineContext, RangeSelection
from app.modules.analysis.geometry import spatial_image
from app.modules.analysis.image_inputs import pet_range_for_ct


class ManualSliceRangeLocator:
    def locate(self, context: PipelineContext) -> RangeSelection:
        from app.modules.imaging.spatial import validate_range
        from app.modules.analysis.image_inputs import shared_reference
        geometries = {kind: context.volumes[kind].metadata['model_input_metadata']['geometry'] for kind in ['t2w', 'ct', 'pet']}
        axes = {kind: geometries[kind]['anatomical_axes']['axial']['axis'] for kind in geometries}
        sizes = {kind: geometries[kind]['shape'][axes[kind]] for kind in geometries}
        if context.request.get('phase') == 'segmentation':
            return RangeSelection((0, sizes['t2w']-1), (0, sizes['ct']-1), (0, sizes['pet']-1),
                {'provider': 'full_volume_segmentation', 'purpose': 'segmentation_full_input',
                 'alignment_ranges_applied': False, 'index_base': 0, 'native_axes': axes, 'end_inclusive': True})
        for kind, key in [('t2w', 'mri_range'), ('ct', 'ct_range')]:
            validate_range(context.request[key], geometries[kind])
        mri = tuple(context.request['mri_range'][key] for key in ['start', 'end'])
        ct = tuple(context.request['ct_range'][key] for key in ['start', 'end'])
        for kind, selected in [('t2w', mri), ('ct', ct)]:
            if not 0 <= selected[0] <= selected[1] < sizes[kind]:
                raise AnalysisError(f"{kind.upper()} 范围超出空间切片数量 {sizes[kind]}")
        common = shared_reference(context, 'ct', 'pet')
        pet = pet_range_for_ct(spatial_image(context.volumes['ct'].image), spatial_image(context.volumes['pet'].image), ct,
            ct_axis=axes['ct'], pet_axis=axes['pet']) if common else (0, sizes['pet'] - 1)
        return RangeSelection(mri, ct, pet, {"provider": "manual_slice_range_v1", "index_base": 0,
            "end_inclusive": True, "native_axes": axes, "range_geometry": context.request.get('range_geometry', {}),
            "pet_range_method": "physical_ct_coverage_on_pet_grid" if common else 'pending_registration', "spatial_slice_counts": sizes})
