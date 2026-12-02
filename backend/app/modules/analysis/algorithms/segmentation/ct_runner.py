"""Isolated CT701 inference with the packaged architecture and native CT grid."""
import json
from contextlib import contextmanager
from functools import lru_cache
from math import prod
import os
from pathlib import Path
from pydoc import locate
import sys
from time import perf_counter
import traceback


def _predictor(weights: Path, device):
    import torch
    from dynamic_network_architectures.architectures.unet import PlainConvUNet
    from nnunetv2.inference.predict_from_raw_data import nnUNetPredictor
    from nnunetv2.utilities.label_handling.label_handling import determine_num_input_channels
    from nnunetv2.utilities.plans_handling.plans_handler import PlansManager

    dataset = json.loads((weights / 'dataset.json').read_text(encoding='utf-8'))
    plans = PlansManager(json.loads((weights / 'plans.json').read_text(encoding='utf-8')))
    # The reference plans use the architecture dictionary. The platform's
    # nnU-Net 2.2 loader otherwise tries to read legacy UNet_* plan fields.
    configuration = plans.get_configuration('2d')
    architecture = configuration.configuration['architecture']
    if architecture['network_class_name'] != f'{PlainConvUNet.__module__}.{PlainConvUNet.__name__}':
        raise ValueError('CT701 模型结构与 Dataset701 的训练计划不一致')
    network_args = dict(architecture['arch_kwargs'])
    for key in architecture['_kw_requires_import']:
        if network_args[key] is not None:
            network_type = locate(network_args[key])
            if network_type is None:
                raise ValueError(f'无法加载 CT701 计划的网络组件：{key}')
            network_args[key] = network_type
    network = PlainConvUNet(
        input_channels=determine_num_input_channels(plans, configuration, dataset),
        num_classes=plans.get_label_manager(dataset).num_segmentation_heads,
        deep_supervision=False, **network_args,
    )
    # Only the installed, snapshotted model artifact is deserialized. It
    # includes metadata besides the tensor state dict.
    checkpoint = torch.load(weights / 'fold_0/checkpoint_final.pth', map_location='cpu', weights_only=False)
    if checkpoint['init_args']['configuration'] != '2d':
        raise ValueError('CT701 模型权重不是 2D 配置')
    predictor = nnUNetPredictor(tile_step_size=.75, use_gaussian=True, use_mirroring=False,
                                device=device, allow_tqdm=False)
    predictor.manual_initialization(network, plans, configuration, [checkpoint['network_weights']],
                                    dataset, checkpoint['trainer_name'], None)
    return predictor


@lru_cache(maxsize=1)
def _loaded_predictor(weights: Path, device):
    predictor = _predictor(weights, device)
    predictor.network.load_state_dict(predictor.list_of_parameters[0])
    predictor.network.to(device)
    return predictor


@contextmanager
def _environment(weights: Path, workspace: Path):
    import SimpleITK as sitk
    import torch

    # The serialized child also serves MRI. Its per-job paths and thread
    # settings must not depend on whether a CT request preceded it.
    settings = {'nnUNet_raw': str(workspace / 'raw'), 'nnUNet_preprocessed': str(workspace / 'preprocessed'),
                'nnUNet_results': str(weights), 'nnUNet_compile': 'false'}
    old_env = {key: os.environ.get(key) for key in settings}
    torch_threads = torch.get_num_threads()
    itk_threads = sitk.ProcessObject.GetGlobalDefaultNumberOfThreads()
    try:
        os.environ.update(settings)
        torch.set_num_threads(4)
        sitk.ProcessObject.SetGlobalDefaultNumberOfThreads(4)
        yield torch.device('cuda' if torch.cuda.is_available() else 'cpu')
    finally:
        torch.set_num_threads(torch_threads)
        sitk.ProcessObject.SetGlobalDefaultNumberOfThreads(itk_threads)
        for key, value in old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def warmup(weights: Path, workspace: Path):
    with _environment(weights, workspace) as device:
        _loaded_predictor(weights, device)
        return device.type


def _preprocessing_configuration(configuration):
    from nnunetv2.preprocessing.preprocessors.default_preprocessor import DefaultPreprocessor
    from nnunetv2.utilities.plans_handling.plans_handler import ConfigurationManager
    from .ct_resampling import parallel_resampler

    if (configuration.preprocessor_class is not DefaultPreprocessor or configuration.previous_stage_name is not None
            or any(configuration.use_mask_for_norm)):
        return configuration

    class SingleVolumePreprocessing(ConfigurationManager):
        @property
        def resampling_fn_data(self):
            return parallel_resampler(super().resampling_fn_data)

        @property
        def resampling_fn_probabilities(self):
            return parallel_resampler(super().resampling_fn_probabilities)

        @property
        def resampling_fn_seg(self):
            # The default preprocessor creates an auxiliary foreground label
            # volume. With no previous stage, the adapter discards it.
            return self._keep_labels

        @staticmethod
        def _keep_labels(labels, *_geometry):
            return labels

    return SingleVolumePreprocessing(configuration.configuration)


def _predict_labels(predictor, voxels, spacing, begin):
    from nnunetv2.inference.data_iterators import PreprocessAdapterFromNpy
    from nnunetv2.inference.export_prediction import convert_predicted_logits_to_segmentation_with_correct_shape
    from nnunetv2.inference.sliding_window_prediction import compute_steps_for_sliding_window

    # Keep the model's intensity resampling, sliding windows and label export
    # identical to nn-U-Net's predict_single_npy_array.
    begin('preprocess', 'CT 全腺：准备模型输入')
    plans = predictor.plans_manager
    configuration = predictor.configuration_manager
    optimized_configuration = _preprocessing_configuration(configuration)
    case = next(PreprocessAdapterFromNpy([voxels], [None], [{'spacing': spacing}], [None],
        plans, predictor.dataset_json, optimized_configuration,
        num_threads_in_multithreaded=1, verbose=predictor.verbose))
    shape = tuple(case['data'].shape)
    patch = tuple(configuration.patch_size)
    in_plane = tuple(max(size, window) for size, window in zip(shape[2:], patch))
    steps = compute_steps_for_sliding_window(in_plane, patch, predictor.tile_step_size)
    windows = shape[1] * prod(map(len, steps))
    begin('inference', f'CT 全腺：{predictor.device.type.upper()} 推理（{windows} 个窗口）')
    logits = predictor.predict_logits_from_preprocessed_data(case['data']).cpu()
    begin('export', 'CT 全腺：恢复掩膜至原网格')
    labels = convert_predicted_logits_to_segmentation_with_correct_shape(
        logits, plans, optimized_configuration, predictor.label_manager, case['data_properties'], return_probabilities=False)
    return labels, {'preprocessed_shape_czyx': list(shape), 'inference_windows': windows}


def _run(request: dict, workspace: Path, progress=lambda stage: None) -> dict:
    with _environment(Path(request['weights']), workspace) as device:
        try:
            return _infer_volume(request, workspace, device, progress)
        finally:
            from nnunetv2.inference.sliding_window_prediction import compute_gaussian
            from nnunetv2.utilities.helpers import empty_cache
            compute_gaussian.cache_clear()
            empty_cache(device)


def _infer_volume(request: dict, workspace: Path, device, progress) -> dict:
    import numpy as np
    import SimpleITK as sitk
    import torch

    from app.modules.analysis.contracts import AnalysisError, PipelineContext, VolumeInput
    from app.modules.analysis.geometry import write_image
    from app.modules.analysis.image_inputs import load_input
    from app.modules.analysis.prostate_location import locate_prostate

    started = phase_start = perf_counter()
    phase = ''
    timings = {}

    def begin(next_phase, label):
        nonlocal phase_start, phase
        current = perf_counter()
        if phase:
            timings[phase] = round(current - phase_start, 3)
        phase, phase_start = next_phase, current
        progress(label)

    weights = Path(request['weights'])
    volume = VolumeInput(request['series_id'], 'ct', Path(request['image']),
                         Path(request['archive']) if request['archive'] else None,
                         {'model_input_metadata': request['model_input_metadata']})
    context = PipelineContext(root=workspace, volumes={'ct': volume}, request={}, model_root=weights)
    begin('read_input', 'CT 全腺：读取 CT 影像')
    adapted = load_input(context, 'ct', target_space='ct_hu')
    ct = adapted.image
    geometry = request['geometry']
    if ct.GetSize() != tuple(geometry['shape']):
        raise AnalysisError('CT 分割输入的尺寸与标准 CT 网格不一致')
    # The reference calls SimpleITKIO.read_images for one scalar 3D volume.
    # Its tensor contract is float32 CZYX with physical spacing in ZYX order.
    # Reuse the HU-adapted volume directly, without a second CT file or read.
    voxels = sitk.GetArrayViewFromImage(ct)[None].astype(np.float32, copy=False)
    if not np.isfinite(voxels).all():
        raise AnalysisError('CT 影像含无效强度，请重新核查')
    # A weight replacement restarts the resident process before this request.
    cached = bool(_loaded_predictor.cache_info().currsize)
    begin('load_model', 'CT 全腺：模型已就绪' if cached else 'CT 全腺：加载模型')
    predictor = _loaded_predictor(weights, device)
    labels, workload = _predict_labels(predictor, voxels, list(ct.GetSpacing()[::-1]), begin)
    labels = np.asarray(labels)
    begin('localization', 'CT 全腺：计算三维质心')
    if (labels.shape != voxels.shape[1:] or labels.dtype.kind not in 'bui'
            or labels.min() < 0 or labels.max() > 1):
        raise AnalysisError('CT701 返回的掩膜尺寸或标签无效')
    del voxels, predictor
    localization = locate_prostate(labels.transpose(2, 1, 0), geometry, volume.series_id, 'ct')
    if localization is None:
        raise AnalysisError('CT 未检出前列腺，无法计算三维质心，请核对 CT 是否覆盖前列腺后重试')
    begin('write_reference', 'CT 全腺：保存分割掩膜')
    reference = sitk.GetImageFromArray(labels.astype(np.uint8, copy=False))
    reference.CopyInformation(ct)
    write_image(reference, Path(request['output']))
    timings[phase] = round(perf_counter() - phase_start, 3)
    return {
        'localization': localization,
        'model': 'Dataset701_ProstateCT', 'configuration': '2d', 'fold': 0,
        'tile_step_size': .75, 'use_gaussian': True, 'use_mirroring': False,
        'foreground_voxels': localization['metadata']['foreground_voxels'], 'device': device.type,
        'device_name': torch.cuda.get_device_name(device) if device.type == 'cuda' else 'CPU',
        'total_seconds': perf_counter() - started, 'input_provenance': adapted.provenance,
        'timings_seconds': timings, **workload,
    }


def _main(request_path: Path, response_path: Path) -> int:
    progress_path = request_path.with_name('progress.txt')

    def progress(stage):
        print(stage, flush=True)
        try:
            progress_path.write_text(stage, encoding='utf-8')
        except OSError:
            # Progress is optional when a polling reader briefly owns the file.
            pass

    try:
        request = json.loads(request_path.read_text(encoding='utf-8'))
        result = {'ok': True, 'runtime': _run(request, request_path.parent, progress)}
    except Exception as error:
        traceback.print_exc()
        result = {'ok': False, 'error': f'CT 前列腺分割失败：{error}'}
    response_path.write_text(json.dumps(result, ensure_ascii=False), encoding='utf-8')
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(_main(Path(sys.argv[1]), Path(sys.argv[2])))
