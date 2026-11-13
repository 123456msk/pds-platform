"""Isolated nnU-Net process: cwd/env/torch compatibility never leak into the API."""
import argparse
import json
import os
import shutil
from pathlib import Path
from time import perf_counter


def run(input_path: Path, weights: Path, output: Path, workspace: Path):
    started = perf_counter()
    workspace.mkdir(parents=True, exist_ok=False)
    os.chdir(workspace)
    os.environ['nnUNet_raw'] = str(workspace / 'nnUnet_paths/nnUNet_raw')
    os.environ['nnUNet_preprocessed'] = str(workspace / 'nnUnet_paths/nnUNet_preprocessed')
    os.environ['nnUNet_results'] = str(weights)
    # The original trusted checkpoints contain model metadata, not just tensors.
    import torch
    original_load = torch.load

    def load_checkpoint(*args, **kwargs):
        kwargs.setdefault('weights_only', False)
        return original_load(*args, **kwargs)

    torch.load = load_checkpoint
    from .runtime import input_check, helpers, segmentation_pipeline
    import numpy as np
    import SimpleITK as sitk
    for relative in [
        'Dataset016_WgSegmentationPNetAndPicai/ImagesTs',
        'Dataset019_ProstateZonesSegmentationWgFilteredLessDilated/ImagesTs',
        'OutcomesWG', 'OutcomesZones',
    ]:
        (workspace / 'nnUnet_paths/nnUNet_raw' / relative).mkdir(parents=True, exist_ok=True)
    (workspace / 'Outputs').mkdir()
    patients = input_check.load_nii_gz_files([str(input_path)])
    timings = segmentation_pipeline.segmentor_pipeline_operation('Outputs', patients)
    prepared = workspace / 'Outputs/prepared_input.nii.gz'
    output.mkdir(parents=True, exist_ok=True)
    shutil.copy2(prepared, output / 'prepared_input.nii.gz')
    helpers.process_masks('Outputs')
    index = json.loads((workspace / 'Outputs/ResampledToOriginalSegmentationPaths.json').read_text())
    if len(index) != 1:
        raise RuntimeError('分割必须恰好输出一个 T2W 体数据')
    paths = next(iter(index.values()))
    masks = {zone: sitk.ReadImage(paths[f'{zone}_binary']) for zone in ['wg', 'pz', 'tz']}
    arrays = {zone: sitk.GetArrayFromImage(image) > 0 for zone, image in masks.items()}
    overlap = arrays['pz'] & arrays['tz']
    # Morphological closing in the V1 runtime can overlap the zones. Resolve
    # those voxels using the corresponding zone probabilities, preserving WG.
    pz_probability = sitk.GetArrayFromImage(sitk.ReadImage(paths['pz_probs']))
    tz_probability = sitk.GetArrayFromImage(sitk.ReadImage(paths['tz_probs']))
    prefer_pz = pz_probability > tz_probability
    arrays['pz'][overlap & ~prefer_pz] = False
    arrays['tz'][overlap & prefer_pz] = False
    arrays['wg'] |= arrays['pz'] | arrays['tz']
    output.mkdir(parents=True, exist_ok=True)
    for zone in ['wg', 'pz', 'tz']:
        image = sitk.GetImageFromArray(arrays[zone].astype(np.uint8))
        image.CopyInformation(masks[zone])
        sitk.WriteImage(image, str(output / f'{zone}.nii.gz'), True)
        shutil.copy2(paths[f'{zone}_probs'], output / f'{zone}_probability.nii.gz')
    (output / 'runtime.json').write_text(json.dumps({
        'device': 'cuda' if torch.cuda.is_available() else 'cpu', 'torch_version': str(torch.__version__),
        'timings_seconds': timings, 'total_seconds': perf_counter() - started,
        'overlap_voxels_resolved': int(overlap.sum()), 'overlap_rule': 'max_zone_probability_ties_to_tz',
    }, indent=2), encoding='utf-8')


if __name__ == '__main__':
    import multiprocessing
    multiprocessing.freeze_support()
    parser = argparse.ArgumentParser()
    for name in ['input', 'weights', 'output', 'workspace']:
        parser.add_argument(f'--{name}', type=Path, required=True)
    args = parser.parse_args()
    run(args.input.resolve(), args.weights.resolve(), args.output.resolve(), args.workspace.resolve())
