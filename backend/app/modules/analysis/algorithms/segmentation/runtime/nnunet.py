"""Thin, reusable nnU-Net inference wrappers for both segmentation stages."""

import os
from time import perf_counter

import torch
from batchgenerators.utilities.file_and_folder_operations import join


os.environ.setdefault("nnUNet_raw", os.path.join("nnUnet_paths", "nnUNet_raw"))
os.environ.setdefault(
    "nnUNet_preprocessed", os.path.join("nnUnet_paths", "nnUNet_preprocessed")
)
os.environ.setdefault("nnUNet_results", os.path.join("nnUnet_paths", "nnUNet_results"))

from nnunetv2.inference.predict_from_raw_data import nnUNetPredictor
from nnunetv2.inference.export_prediction import export_prediction_from_logits
from nnunetv2.inference.sliding_window_prediction import compute_gaussian
from nnunetv2.paths import nnUNet_raw, nnUNet_results
from nnunetv2.utilities.helpers import empty_cache
from nnunetv2.utilities.utils import create_lists_from_splitted_dataset_folder


TILE_STEP_SIZE = 0.5
USE_MIRRORING = True
PREPROCESS_WORKERS = 2
EXPORT_WORKERS = 2
progress = lambda stage: None


def select_device(cuda_available: bool | None = None) -> torch.device:
    """Choose CUDA when usable and otherwise provide an explicit CPU fallback."""
    available = torch.cuda.is_available() if cuda_available is None else cuda_available
    return torch.device("cuda" if available else "cpu")


class BaseNNUnetModule:
    """Shared model loading, prediction, and output path handling."""

    output_prefix = ""
    predictor = None
    initialized_model_folder = None

    def __init__(self, input_path: str, output_path: str):
        started = perf_counter()
        self.input_path = input_path
        self.output_path = output_path
        self.timings = {}
        model_folder = join(
            nnUNet_results,
            self.input_path,
            "nnUNetTrainer__nnUNetPlans__3d_fullres",
        )
        model_class = type(self)
        if model_class.predictor is None:
            device = select_device()
            model_class.predictor = nnUNetPredictor(
                tile_step_size=TILE_STEP_SIZE,
                use_gaussian=True,
                use_mirroring=USE_MIRRORING,
                perform_everything_on_gpu=device.type == "cuda",
                device=device,
                verbose=False,
                verbose_preprocessing=False,
                allow_tqdm=False,
            )
        if model_class.initialized_model_folder != model_folder:
            progress('MRI 全腺：加载模型' if self.output_prefix == 'ProstateWG_' else 'MRI 分区：加载模型')
            model_class.predictor.initialize_from_trained_model_folder(
                model_folder,
                use_folds=(0,),
                checkpoint_name="checkpoint_final.pth",
            )
            model_class.initialized_model_folder = model_folder
        self.timings['model_loading'] = round(perf_counter() - started, 3)

    def prediction(self) -> None:
        predictor = type(self).predictor
        source = join(nnUNet_raw, self.input_path, "ImagesTs")
        cases = create_lists_from_splitted_dataset_folder(source, predictor.dataset_json['file_ending'])
        # A platform job contains one volume. Spawning preprocessing managers
        # and export pools for each of its two models only adds Python/PyTorch
        # startup and IPC. Use the SAME nnU-Net preprocessing, tensor conversion,
        # prediction and export functions synchronously in the isolated runner.
        # Keep nnU-Net's batch path for callers with multiple cases or cascades.
        if len(cases) == 1 and predictor.configuration_manager.previous_stage_name is None:
            self._predict_single_case(cases[0])
            return
        type(self).predictor.predict_from_files(
            source,
            join(nnUNet_raw, self.output_path),
            save_probabilities=True,
            overwrite=True,
            num_processes_preprocessing=PREPROCESS_WORKERS,
            num_processes_segmentation_export=EXPORT_WORKERS,
            folder_with_segs_from_prev_stage=None,
            num_parts=1,
            part_id=0,
        )

    def _predict_single_case(self, files: list[str]) -> None:
        predictor = type(self).predictor
        started = perf_counter()
        label = 'MRI 全腺' if self.output_prefix == 'ProstateWG_' else 'MRI 分区'
        progress(f'{label}：准备模型输入')
        preprocessor = predictor.configuration_manager.preprocessor_class(verbose=predictor.verbose_preprocessing)
        data, _, properties = preprocessor.run_case(
            files, None, predictor.plans_manager, predictor.configuration_manager, predictor.dataset_json)
        # Identical to preprocessing_iterator_fromfiles, without serialization.
        data = torch.from_numpy(data).contiguous().float()
        if predictor.device.type == 'cuda':
            data = data.pin_memory()
        self.timings['preprocessing'] = round(perf_counter() - started, 3)
        case_id = os.path.basename(files[0])[:-(len(predictor.dataset_json['file_ending']) + 5)]
        destination = join(nnUNet_raw, self.output_path)
        os.makedirs(destination, exist_ok=True)
        print(f'Predicting {case_id}: device={predictor.device}, single-case synchronous I/O', flush=True)
        try:
            started = perf_counter()
            progress(f'{label}：{predictor.device.type.upper()} 推理')
            logits = predictor.predict_logits_from_preprocessed_data(data).cpu()
            self.timings['inference'] = round(perf_counter() - started, 3)
            started = perf_counter()
            progress(f'{label}：导出掩膜和概率图')
            export_prediction_from_logits(logits, properties, predictor.configuration_manager,
                predictor.plans_manager, predictor.dataset_json, join(destination, case_id), True)
            self.timings['export'] = round(perf_counter() - started, 3)
        finally:
            # Match predict_from_data_iterator's cleanup, including on error.
            compute_gaussian.cache_clear()
            empty_cache(predictor.device)

    def return_paths(self, **patient_mappings: dict) -> dict:
        patients = next(iter(patient_mappings.values()))
        output_directory = join(nnUNet_raw, self.output_path)
        return {
            key: {
                "binary": os.path.join(
                    output_directory,
                    f"{self.output_prefix}{key}.nii.gz",
                ),
                "probs": os.path.join(
                    output_directory,
                    f"{self.output_prefix}{key}.npz",
                ),
            }
            for key in patients
        }


class WGNNUnet(BaseNNUnetModule):
    output_prefix = "ProstateWG_"


class ZonesNNUnet(BaseNNUnetModule):
    output_prefix = "ProstateZonesFilteredLessDilated_ProstateZones_"
