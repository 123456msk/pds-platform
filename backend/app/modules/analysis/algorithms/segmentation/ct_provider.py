"""Segment the prostate on CT with Dataset701 for centroid alignment."""
from pathlib import Path
from tempfile import TemporaryDirectory

import nibabel as nib
import numpy as np

from app.modules.analysis.contracts import AnalysisError, MaskSet, PipelineContext
from app.modules.imaging.spatial import describe_image, describe_path
from .resident import infer_ct


CT701_MODEL_DIR = Path('ct_segmentation/Dataset701_ProstateCT/nnUNetTrainer__nnUNetPlans__2d')
CT701_ARTIFACTS = tuple((CT701_MODEL_DIR / name).as_posix() for name in (
    'plans.json', 'dataset.json', 'fold_0/checkpoint_final.pth',
))


class Ct701ProstateSegmenter:
    def segment(self, context: PipelineContext) -> tuple[MaskSet, dict]:
        source = context.volumes['ct']
        image = nib.load(source.image)
        if image.ndim != 3 and not (image.ndim == 4 and image.shape[3] == 1):
            raise AnalysisError('CT 前列腺分割需要一个三维 CT 体数据')
        geometry = describe_image(image)
        if geometry['canonical_orientation'] != 'LPI':
            raise AnalysisError('CT 前列腺分割需要统一为 LPI 方向的标准 CT 影像')
        for relative in CT701_ARTIFACTS:
            if not (context.model_root / relative).is_file():
                raise AnalysisError(f'CT 前列腺分割模型文件缺失：{relative}')

        results = context.root / 'results'
        results.mkdir(parents=True, exist_ok=True)
        output = results / 'ct_prostate_localization_mask.nii.gz'
        metadata = source.metadata.get('model_input_metadata', {})
        context.progress('CT 全腺：准备分割输入')
        with TemporaryDirectory(prefix='.ct701-', dir=context.root) as temporary:
            workspace = Path(temporary)
            request = {
                'series_id': source.series_id,
                'image': str(source.image.resolve()),
                'archive': str(source.archive.resolve()) if source.archive else None,
                'model_input_metadata': {
                    'intensity': metadata.get('intensity', {}),
                    'geometry': {'grid_id': geometry['grid_id']},
                    'reference_id': metadata.get('reference_id', ''),
                },
                'geometry': geometry,
                'weights': str((context.model_root / CT701_MODEL_DIR).resolve()),
                'output': str(output.resolve()),
            }
            runtime = infer_ct(context, request, workspace, results)

        context.progress('CT 全腺：校验分割结果')
        actual = describe_path(output)
        if (not actual['spatial_verified'] or actual['shape'] != geometry['shape']
                or not np.allclose(actual['affine_lps'], geometry['affine_lps'], atol=1e-4, rtol=0)):
            raise AnalysisError('CT 前列腺分割掩膜与标准 CT 影像网格不一致')
        localization = runtime.pop('localization')
        reference_metadata = {
            **runtime, 'purpose': 'prostate_localization_reference', 'scope': 'complete_ct',
            'mask_output_grid': 'full_standard_image', 'input_geometry': geometry,
            'reference_id': metadata.get('reference_id', ''),
        }
        reference = MaskSet(source.series_id, 'ct', source.image, {'wg': output}, reference_metadata)
        localization['metadata'] = {**reference_metadata, **localization.get('metadata', {})}
        return reference, localization
