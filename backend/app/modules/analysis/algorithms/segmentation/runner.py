"""Isolated nnU-Net process: cwd/env/torch compatibility never leak into the API."""
import argparse
import json
import os
import shutil
import sys
import traceback
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from time import perf_counter


def load_runtime(weights: Path, workspace: Path, progress):
    workspace.mkdir(parents=True, exist_ok=False)
    os.chdir(workspace)
    os.environ['nnUNet_raw'] = str(workspace / 'nnUnet_paths/nnUNet_raw')
    os.environ['nnUNet_preprocessed'] = str(workspace / 'nnUnet_paths/nnUNet_preprocessed')
    os.environ['nnUNet_results'] = str(weights)
    # The original trusted checkpoints contain model metadata, not just tensors.
    import torch
    original_load = getattr(torch.load, '_pds_original', torch.load)

    def load_checkpoint(*args, **kwargs):
        kwargs.setdefault('weights_only', False)
        return original_load(*args, **kwargs)

    load_checkpoint._pds_original = original_load
    torch.load = load_checkpoint
    from .runtime import input_check, helpers, segmentation_pipeline, nnunet
    # nnU-Net captures paths on import. Refresh its wrapper for every request;
    # loaded networks remain reusable, but no file path belongs to an old job.
    nnunet.nnUNet_raw = os.environ['nnUNet_raw']
    nnunet.nnUNet_results = str(weights)
    nnunet.progress = progress
    segmentation_pipeline.progress = progress
    return torch, input_check, helpers, segmentation_pipeline, nnunet


def warmup(weights: Path, workspace: Path, progress):
    torch, _, _, _, nnunet = load_runtime(weights, workspace, progress)
    models = (
        nnunet.WGNNUnet("Dataset016_WgSegmentationPNetAndPicai", "OutcomesWG"),
        nnunet.ZonesNNUnet("Dataset019_ProstateZonesSegmentationWgFilteredLessDilated", "OutcomesZones"),
    )
    for model in models:
        predictor = model.predictor
        network = getattr(predictor.network, '_orig_mod', predictor.network)
        network.load_state_dict(predictor.list_of_parameters[0])
        predictor.network.to(predictor.device)
    return 'cuda' if torch.cuda.is_available() else 'cpu'


def run(input_path: Path, weights: Path, output: Path, workspace: Path, progress=lambda stage: None):
    started = perf_counter()
    torch, input_check, helpers, segmentation_pipeline, _ = load_runtime(weights, workspace, progress)
    if torch.cuda.is_available():
        torch.cuda.reset_peak_memory_stats()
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
        sitk.WriteImage(image, str(output / f'mri{zone}_mask.nii.gz'), True)
        shutil.copy2(paths[f'{zone}_probs'], output / f'mri{zone}_probability.nii.gz')
    return {
        'device': 'cuda' if torch.cuda.is_available() else 'cpu', 'torch_version': str(torch.__version__),
        'device_name': torch.cuda.get_device_name(0) if torch.cuda.is_available() else 'CPU',
        'gpu_peak_allocated_bytes': torch.cuda.max_memory_allocated() if torch.cuda.is_available() else 0,
        'timings_seconds': timings, 'total_seconds': perf_counter() - started,
        'overlap_voxels_resolved': int(overlap.sum()), 'overlap_rule': 'max_zone_probability_ties_to_tz',
    }


def atomic_json(path, value):
    path = Path(path)
    temporary = path.with_suffix('.writing')
    temporary.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')
    temporary.replace(path)


def report_progress(path: Path, stage: str):
    # On Windows the poller's open handle can block a rename. The poller can
    # skip a partial JSON read, and progress must never interrupt inference.
    try:
        path.write_text(json.dumps({'stage': stage}), encoding='utf-8')
    except OSError:
        pass


def serve():
    initial_cwd = Path.cwd()
    for line in sys.stdin:
        request = json.loads(line)
        output = Path(request['output'])
        progress_file = Path(request['progress'])
        output.mkdir(parents=True, exist_ok=True)
        is_ct = request.get('modality') == 'ct'
        log_path = output / ('ct701_inference.log' if is_ct else 'inference.log')
        with log_path.open('w', encoding='utf-8') as log, redirect_stdout(log), redirect_stderr(log):
            try:
                def progress(stage):
                    report_progress(progress_file, stage)

                if is_ct:
                    from . import ct_runner
                    workspace = Path(request['workspace']).resolve()
                    if request.get('warmup'):
                        result = {'ok': True, 'device': ct_runner.warmup(Path(request['weights']).resolve(), workspace)}
                    else:
                        result = {'ok': True, 'runtime': ct_runner._run(request['ct_input'], workspace, progress)}
                elif request.get('warmup'):
                    device = warmup(Path(request['weights']).resolve(), Path(request['workspace']).resolve(), progress)
                    result = {'ok': True, 'device': device}
                else:
                    runtime = run(*(Path(request[key]).resolve() for key in ('input', 'weights', 'output', 'workspace')), progress=progress)
                    result = {'ok': True, 'runtime': runtime}
            except Exception as error:
                traceback.print_exc()
                result = {'ok': False, 'error': f'分割失败：{error}'}
            finally:
                # Parent removes the per-job workspace after publishing.
                os.chdir(initial_cwd)
            log.flush()
        atomic_json(request['response'], result)


if __name__ == '__main__':
    import multiprocessing
    multiprocessing.freeze_support()
    parser = argparse.ArgumentParser()
    parser.add_argument('--serve', action='store_true')
    for name in ['input', 'weights', 'output', 'workspace']:
        parser.add_argument(f'--{name}', type=Path)
    args = parser.parse_args()
    if args.serve:
        serve()
    else:
        if any(getattr(args, key) is None for key in ('input', 'weights', 'output', 'workspace')):
            parser.error('--input, --weights, --output and --workspace are required')
        print(json.dumps(run(args.input.resolve(), args.weights.resolve(), args.output.resolve(), args.workspace.resolve())))
