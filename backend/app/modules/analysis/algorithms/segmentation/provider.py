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
        input_dir = context.root / 'input'
        results_dir = context.root / 'results'
        input_dir.mkdir(parents=True)
        results_dir.mkdir(parents=True, exist_ok=True)
        # Segmentation always receives the complete T2W volume. Physician slice
        # selections are alignment ROIs, never segmentation input restrictions.
        from app.modules.analysis.geometry import spatial_image, write_image
        reference = spatial_image(context.volumes['t2w'].image)
        # A lossless axis permutation/flip makes equivalent native storage
        # orders identical for this model. It never selects or drops slices.
        model_input = write_image(sitk.DICOMOrient(reference, 'LPS'), input_dir / 'mri.nii.gz')
        from .resident import infer
        runtime = infer(context, model_input, context.model_root / self.model_subdir, results_dir)
        # prepared_input is an nnU-Net internal tensor snapshot with no
        # clinical value; the published input is mri.nii.gz itself.
        (results_dir / 'prepared_input.nii.gz').unlink(missing_ok=True)
        context.progress('恢复标准影像网格并保存分割结果')
        for zone in ZONES:
            for suffix, interpolator, dtype in [('_mask', sitk.sitkNearestNeighbor, sitk.sitkUInt8),
                ('_probability', sitk.sitkLinear, sitk.sitkFloat32)]:
                path = results_dir / f'mri{zone}{suffix}.nii.gz'
                output = spatial_image(path)
                write_image(sitk.Resample(output, reference, sitk.Transform(3, sitk.sitkIdentity), interpolator, 0, dtype), path)
        runtime.update(input_scope='complete_t2w', alignment_ranges_applied=False,
            model_input='input/mri.nii.gz', mask_output_grid='full_standard_image',
            spatial_contract='canonical-lpi-mm-v3',
            input_geometry=context.volumes['t2w'].metadata['model_input_metadata']['geometry'],
            reference_id=context.volumes['t2w'].metadata['model_input_metadata'].get('reference_id', ''),
            transform_chain=[{'operation': 'full_volume_LPS_axis_reorientation', 'all_voxels_preserved': True},
                {'operation': 'existing_model_resample_crop_pad', 'physical_geometry_preserved': True},
                {'operation': 'resample_to_standard_input', 'interpolation': 'nearest_neighbor'}])
        return MaskSet(context.volumes['t2w'].series_id, 't2w', context.volumes['t2w'].image,
            {zone: results_dir / f'mri{zone}_mask.nii.gz' for zone in ZONES}, runtime)
