import json
import os
import signal
import subprocess
import sys
import time
import SimpleITK as sitk
from pathlib import Path
from app.modules.analysis.contracts import AnalysisError, MaskSet, PipelineContext, RangeSelection, ZONES

DATASETS = ['Dataset016_WgSegmentationPNetAndPicai', 'Dataset019_ProstateZonesSegmentationWgFilteredLessDilated']


def checkpoint_paths(model_root: Path, model_subdir: str = 'segmentation') -> list[Path]:
    return [model_root / model_subdir / dataset / 'nnUNetTrainer__nnUNetPlans__3d_fullres/fold_0/checkpoint_final.pth' for dataset in DATASETS]


def stop_process(process: subprocess.Popen):
    if process.poll() is not None:
        return
    if os.name == 'nt':
        subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'], capture_output=True, check=False)
    else:
        os.killpg(process.pid, signal.SIGTERM)
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


class NnUNetProstateSegmenter:
    def __init__(self, model_subdir: str = 'segmentation'):
        self.model_subdir = model_subdir

    def segment(self, context: PipelineContext, ranges: RangeSelection) -> MaskSet:
        for path in checkpoint_paths(context.model_root, self.model_subdir):
            if not path.is_file():
                raise AnalysisError(f'分割权重缺失：{path.name}')
        directory = context.root / 'segmentation/t2w'
        directory.mkdir(parents=True)
        # Segmentation always receives the complete T2W volume. Physician slice
        # selections are alignment ROIs, never segmentation input restrictions.
        from app.modules.analysis.geometry import spatial_image, write_image
        reference = spatial_image(context.volumes['t2w'].image)
        # A lossless axis permutation/flip makes equivalent native storage
        # orders identical for this model. It never selects or drops slices.
        model_input = write_image(sitk.DICOMOrient(reference, 'LPS'), directory / 'model_input.nii.gz')
        command = [sys.executable, '-B', '-m', 'app.modules.analysis.algorithms.segmentation.runner',
            '--input', str(model_input), '--weights', str(context.model_root / self.model_subdir),
            '--output', str(directory), '--workspace', str(context.root / '.nnunet-workspace')]
        log = directory / 'inference.log'
        environment = {**os.environ, 'PYTHONUNBUFFERED': '1', 'PYTHONDONTWRITEBYTECODE': '1'}
        with log.open('w', encoding='utf-8') as stream:
            process = subprocess.Popen(command, cwd=Path(__file__).resolve().parents[5], env=environment,
                stdout=stream, stderr=subprocess.STDOUT, start_new_session=os.name != 'nt',
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
            started = time.monotonic()
            try:
                while process.poll() is None:
                    context.checkpoint()
                    if time.monotonic() - started > context.timeout_seconds:
                        raise AnalysisError('分割推理超过任务时限')
                    time.sleep(0.5)
                if process.returncode:
                    raise AnalysisError(f'分割推理失败（退出码 {process.returncode}），详情见 inference.log')
            finally:
                stop_process(process)
        runtime = json.loads((directory / 'runtime.json').read_text(encoding='utf-8'))
        for zone in ZONES:
            for suffix, interpolator, dtype in [('', sitk.sitkNearestNeighbor, sitk.sitkUInt8),
                ('_probability', sitk.sitkLinear, sitk.sitkFloat32)]:
                path = directory / f'{zone}{suffix}.nii.gz'
                output = spatial_image(path)
                write_image(sitk.Resample(output, reference, sitk.Transform(3, sitk.sitkIdentity), interpolator, 0, dtype), path)
        runtime.update(input_scope='complete_t2w', alignment_ranges_applied=False,
            model_input='segmentation/t2w/model_input.nii.gz', mask_output_grid='full_standard_image',
            spatial_contract='canonical-lpi-mm-v3',
            input_geometry=context.volumes['t2w'].metadata['model_input_metadata']['geometry'],
            reference_id=context.volumes['t2w'].metadata['model_input_metadata'].get('reference_id', ''),
            transform_chain=[{'operation': 'full_volume_LPS_axis_reorientation', 'all_voxels_preserved': True},
                {'operation': 'existing_model_resample_crop_pad', 'physical_geometry_preserved': True},
                {'operation': 'resample_to_standard_input', 'interpolation': 'nearest_neighbor'}])
        return MaskSet(context.volumes['t2w'].series_id, 't2w', context.volumes['t2w'].image,
            {zone: directory / f'{zone}.nii.gz' for zone in ZONES}, runtime)
