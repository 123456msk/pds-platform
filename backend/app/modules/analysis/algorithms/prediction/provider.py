"""V1 PET PZ/TZ radiomics + clinical features; replace this provider independently."""
import csv
import math
from itertools import product
from functools import lru_cache
from app.modules.analysis.contracts import AnalysisError, MaskSet, PipelineContext, ZONE_LABELS, ZONES


@lru_cache(maxsize=2)
def _load_model(path, verified_identity):
    import joblib
    return joblib.load(path)


def native_pet_crop(image, reference):
    """Extract the confirmed PET grid without changing stored pixel intensities.

    NIfTI float32 headers can round a cropped origin by a few micrometres.
    Resampling an otherwise identical lattice would interpolate stored counts.
    Verify the whole reference lattice before accepting integer voxel offsets.
    """
    import numpy as np
    import SimpleITK as sitk
    size = np.asarray(reference.GetSize(), dtype=np.int64)
    origin = np.asarray(image.TransformPhysicalPointToContinuousIndex(reference.GetOrigin()))
    start = np.rint(origin).astype(np.int64)
    for index in product(*[(0, int(count)-1) for count in size]):
        physical = reference.TransformIndexToPhysicalPoint(index)
        actual = image.TransformPhysicalPointToContinuousIndex(physical)
        if not np.allclose(actual, start + index, atol=1e-3, rtol=0):
            raise AnalysisError('当前预测模型要求 PET 原生网格，请重新对齐，不能插值改变原始 PET 强度')
    if np.any(start < 0) or np.any(start + size > image.GetSize()):
        raise AnalysisError('PET 对齐范围超出原始影像')
    return sitk.RegionOfInterest(image, size.tolist(), start.tolist()), start.tolist()


def feature_range_for_masks(item: MaskSet, mask_images=None, *, required_zones=()) -> dict:
    """Retain reviewed ROI context while including every confirmed mask voxel.

    The viewer edits masks on the full standard grid. A later translation may
    extend beyond the original alignment slab, so feature extraction must not
    silently cut away the physician's confirmed changes.
    """
    import numpy as np
    import SimpleITK as sitk
    if mask_images is None:
        from app.modules.analysis.geometry import spatial_image, validate_masks
        validate_masks(item)
        mask_images = {zone: spatial_image(item.masks[zone]) for zone in ZONES}
    selected = item.metadata.get('analysis_range')
    if not isinstance(selected, dict):
        raise AnalysisError('预测缺少对齐范围，请重新对齐')
    axis, first, last = (selected.get(key) for key in ('axis', 'start', 'end'))
    shape = mask_images['wg'].GetSize()
    if any(not isinstance(value, int) or isinstance(value, bool) for value in (axis, first, last)) or axis not in (0, 1, 2) or not 0 <= first <= last < shape[axis]:
        raise AnalysisError('对齐范围无效，请重新对齐')
    actual_first, actual_last = first, last
    # SimpleITK arrays index in z, y, x order while the saved range is native x, y, z.
    other_axes = tuple(value for value in range(3) if value != 2 - axis)
    missing = []
    for zone, image in mask_images.items():
        occupied = np.flatnonzero(np.any(sitk.GetArrayViewFromImage(image), axis=other_axes))
        if occupied.size:
            actual_first = min(actual_first, int(occupied[0]))
            actual_last = max(actual_last, int(occupied[-1]))
        elif zone in required_zones:
            missing.append(ZONE_LABELS[zone])
    if missing:
        modality = 'MRI' if item.kind == 't2w' else item.kind.upper()
        raise AnalysisError(f"{modality} 的{'、'.join(missing)}掩膜为空，当前风险模型需要这些区域才能计算")
    requested = {'axis': axis, 'start': first, 'end': last}
    actual = {'axis': axis, 'start': actual_first, 'end': actual_last}
    return {'requested_alignment_range': requested, 'actual_feature_range': actual,
        'expanded_for_confirmed_masks': actual != requested}


class PetRadiomicsGbdtPredictor:
    def __init__(self, model_subdir: str = 'prediction', pet_intensity_space: str = 'pet_raw'):
        self.model_subdir = model_subdir
        self.pet_intensity_space = pet_intensity_space

    def predict(self, context: PipelineContext, aligned: list[MaskSet]) -> dict:
        import pandas as pd
        from .clinical_features import CLINICAL_FEATURE_ORDER, build_clinical_features
        from .radiomics_features import extract_pz_tz_features
        input_dir = context.root / 'input'
        results_dir = context.root / 'results'
        input_dir.mkdir(parents=True)
        results_dir.mkdir(parents=True)
        views = context.root / '.feature-input'
        views.mkdir(parents=True)
        by_kind = {item.kind: item for item in aligned}
        from app.modules.analysis.image_inputs import load_input
        from app.modules.analysis.geometry import spatial_image, write_image, same_grid, validate_masks
        from app.modules.imaging.spatial import native_crop
        import SimpleITK as sitk

        # The trained model consumes PET radiomics on PZ/TZ masks plus clinical
        # features only; MRI masks are not part of its feature set.
        item = by_kind.get('pet')
        if item is None:
            raise AnalysisError('预测缺少 PET 影像与分区 mask')
        if not any(item is checked for checked in context.validated_masks):
            validate_masks(item)
        masks = {}
        for zone in ZONES:
            context.checkpoint()
            masks[zone] = spatial_image(item.masks[zone])
        feature_ranges = feature_range_for_masks(item, masks, required_zones=ZONES)
        selection = feature_ranges['actual_feature_range']
        interval = selection['start'], selection['end']
        cropped = {}
        for zone in ZONES:
            context.checkpoint()
            cropped[zone] = native_crop(masks.pop(zone), interval, selection['axis'])

        # Display/registration retains quantitative rescaled PET. Only this
        # provider's adapter chooses the declared training-input convention.
        adapted = load_input(context, 'pet', target_space=self.pet_intensity_space)
        if adapted.intensity_space != self.pet_intensity_space:
            raise AnalysisError('PET 强度适配结果与模型契约不一致')
        reference = native_crop(spatial_image(item.image), (selection['start'], selection['end']), selection['axis'])
        model_pet, native_start = native_pet_crop(adapted.image, reference)
        if not same_grid(model_pet, reference):
            raise AnalysisError('PET 模型输入与当前掩膜网格不一致')
        pet_provenance = {**adapted.provenance, 'model_input_grid': 'native_crop_no_interpolation',
            'model_input_native_start': native_start, 'model_input_size': list(model_pet.GetSize()),
            'feature_range': feature_ranges}
        # Published model input: one image plus three zone masks (WG/PZ/TZ).
        write_image(model_pet, input_dir / 'pet.nii.gz')
        write_image(sitk.DICOMOrient(cropped['wg'], 'LPS'), input_dir / 'petwg_mask.nii.gz')
        write_image(sitk.DICOMOrient(cropped['pz'], 'LPS'), input_dir / 'petpz_mask.nii.gz')
        write_image(sitk.DICOMOrient(cropped['tz'], 'LPS'), input_dir / 'pettz_mask.nii.gz')
        # Keep the legacy training axes and the same on-disk NIfTI round trip.
        write_image(sitk.DICOMOrient(model_pet, 'LPS'), views / 'pet.nii.gz')
        for zone in ('wg', 'pz', 'tz'):
            write_image(sitk.DICOMOrient(cropped[zone], 'LPS'), views / f'pet{zone}_mask.nii.gz')
        context.checkpoint()
        clinical, clinical_details = build_clinical_features(context.request['clinical'], views)
        defaulted = context.request.get('clinical_defaulted', [])
        if defaulted:
            clinical_details['defaulted_patient_fields'] = defaulted
            if 'age' in defaulted:
                clinical_details['feature_sources']['age'] = 'missing age, default 0'
            if 'psa' in defaulted:
                clinical_details['feature_sources'].update(PSA='missing PSA, default 0', psad='default PSA / PET WG volume_ml')
            if 'ft_psa' in defaulted:
                clinical_details['feature_sources']['f_tPSA'] = 'missing f/tPSA, default 0'
        radiomics, radiomics_details = extract_pz_tz_features(views, context.model_root / self.model_subdir / 'radiomics_params.yaml', context.progress)
        features = {**radiomics, **{name: clinical[name] for name in CLINICAL_FEATURE_ORDER if name != 'volume_ml'}}
        context.progress('CPU：加载预测模型并计算风险')
        model = _load_model(str((context.model_root / self.model_subdir / 'prostate_cancer_pipeline.pkl').resolve()),
                            tuple(sorted(context.model_identity.items())))
        expected = list(model.feature_names_in_)
        if set(expected) != set(features):
            raise AnalysisError(f'预测特征与训练模型不一致：缺少 {len(set(expected) - set(features))} 项，多出 {len(set(features) - set(expected))} 项')
        if any(not isinstance(value, (int, float)) or not math.isfinite(value) for value in features.values()):
            raise AnalysisError('预测特征含空值、非数值或非有限数值')
        context.checkpoint()
        frame = pd.DataFrame([[features[name] for name in expected]], columns=expected)
        probabilities = model.predict_proba(frame)[0]
        classes = [value.item() if hasattr(value, 'item') else value for value in model.classes_]
        if 1 not in classes:
            raise AnalysisError('预测模型缺少恶性标签 1')
        probability = float(probabilities[classes.index(1)])
        if not math.isfinite(probability) or not 0 <= probability <= 1:
            raise AnalysisError('预测模型返回了无效概率')
        with (results_dir / 'features.csv').open('w', newline='', encoding='utf-8-sig') as stream:
            writer = csv.writer(stream); writer.writerow(expected); writer.writerow([features[name] for name in expected])
        return {'malignant_probability': probability, 'probability_percent': probability * 100,
            'feature_count': len(expected), 'model_classes': classes,
            'risk_level': 'unknown', 'dwi_adc_used_by_current_predictor': False,
            'feature_ranges': feature_ranges,
            'pet_intensity_space': self.pet_intensity_space, 'pet_input_provenance': pet_provenance,
            'features': features, 'clinical_details': clinical_details, 'radiomics_details': radiomics_details,
            'feature_preprocessing': {'roi': 'alignment_context_including_all_confirmed_mask_voxels',
                'ranges': feature_ranges, 'voxel_axes': 'LPS',
                'interpolation': 'none', 'shared_input_orientation': 'LPI'},
            'excluded_from_model': ['volume_ml'], 'used_modalities': ['PET image/masks']}
