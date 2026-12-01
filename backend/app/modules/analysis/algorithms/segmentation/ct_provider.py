"""Locate the CT prostate with Dataset701 for the staged workflow."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

import nibabel as nib
import numpy as np

from app.core.processes import stop_process
from app.modules.analysis.contracts import AnalysisError, MaskSet, PipelineContext
from app.modules.imaging.spatial import describe_image, describe_path


CT701_MODEL_DIR = Path('ct_segmentation/Dataset701_ProstateCT/nnUNetTrainer__nnUNetPlans__2d')
CT701_ARTIFACTS = tuple((CT701_MODEL_DIR / name).as_posix() for name in (
    'plans.json', 'dataset.json', 'fold_0/checkpoint_final.pth',
))


class Ct701ProstateSegmenter:
    def segment(self, context: PipelineContext) -> tuple[MaskSet, dict]:
        source = context.volumes['ct']
        image = nib.load(source.image)
        if image.ndim != 3 and not (image.ndim == 4 and image.shape[3] == 1):
            raise AnalysisError('CT 前列腺定位需要一个三维 CT 体数据')
        geometry = describe_image(image)
        if geometry['canonical_orientation'] != 'LPI':
            raise AnalysisError('CT 前列腺定位需要统一为 LPI 方向的标准 CT 影像')
        for relative in CT701_ARTIFACTS:
            if not (context.model_root / relative).is_file():
                raise AnalysisError(f'CT 前列腺定位模型文件缺失：{relative}')

        results = context.root / 'results'
        results.mkdir(parents=True, exist_ok=True)
        output = results / 'ct_prostate_localization_mask.nii.gz'
        metadata = source.metadata.get('model_input_metadata', {})
        context.progress('定位 CT 前列腺起始层')
        with TemporaryDirectory(prefix='.ct701-', dir=context.root) as temporary:
            workspace = Path(temporary)
            request = workspace / 'request.json'
            response = workspace / 'response.json'
            request.write_text(json.dumps({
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
            }), encoding='utf-8')
            runtime = _run_ct_process(context, request, response, results / 'ct701_inference.log')

        context.progress('校验 CT 前列腺定位结果')
        actual = describe_path(output)
        if (not actual['spatial_verified'] or actual['shape'] != geometry['shape']
                or not np.allclose(actual['affine_lps'], geometry['affine_lps'], atol=1e-4, rtol=0)):
            raise AnalysisError('CT 定位参考掩膜与标准 CT 影像网格不一致')
        localization = runtime.pop('localization')
        reference_metadata = {
            **runtime, 'purpose': 'prostate_localization_reference', 'scope': 'complete_ct',
            'mask_output_grid': 'full_standard_image', 'input_geometry': geometry,
            'reference_id': metadata.get('reference_id', ''),
        }
        reference = MaskSet(source.series_id, 'ct', source.image, {'wg': output}, reference_metadata)
        localization['metadata'] = {**reference_metadata, **localization.get('metadata', {})}
        return reference, localization


def _run_ct_process(context: PipelineContext, request: Path, response: Path, log_path: Path) -> dict:
    context.checkpoint()
    started = time.monotonic()
    progress_path = request.with_name('progress.txt')
    with log_path.open('wb') as log:
        process = subprocess.Popen(
            [sys.executable, '-B', '-m', 'app.modules.analysis.algorithms.segmentation.ct_runner',
             str(request), str(response)],
            cwd=Path(__file__).resolve().parents[5],
            env={**os.environ, 'PYTHONUNBUFFERED': '1', 'PYTHONIOENCODING': 'utf-8'},
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            start_new_session=os.name != 'nt',
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
        )
        try:
            last_stage = ''
            while process.poll() is None:
                context.checkpoint()
                if time.monotonic() - started > context.timeout_seconds:
                    raise AnalysisError('CT 前列腺定位超过任务时限')
                try:
                    stage = progress_path.read_text(encoding='utf-8').strip()
                except (OSError, UnicodeError):
                    stage = ''
                if stage and stage != last_stage:
                    context.progress(stage)
                    last_stage = stage
                time.sleep(.15)
        except BaseException:
            stop_process(process)
            raise

    context.checkpoint()
    try:
        result = json.loads(response.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        raise AnalysisError('CT 前列腺定位进程未返回结果，详情见 ct701_inference.log') from None
    if process.returncode or not result.get('ok'):
        raise AnalysisError(result.get('error') or 'CT 前列腺定位失败，详情见 ct701_inference.log')
    return result['runtime']
