"""Thin, reusable nnU-Net inference wrappers for both segmentation stages."""

import os

import torch
from batchgenerators.utilities.file_and_folder_operations import join


os.environ.setdefault("nnUNet_raw", os.path.join("nnUnet_paths", "nnUNet_raw"))
os.environ.setdefault(
    "nnUNet_preprocessed", os.path.join("nnUnet_paths", "nnUNet_preprocessed")
)
os.environ.setdefault("nnUNet_results", os.path.join("nnUnet_paths", "nnUNet_results"))

from nnunetv2.inference.predict_from_raw_data import nnUNetPredictor
from nnunetv2.paths import nnUNet_raw, nnUNet_results


TILE_STEP_SIZE = 0.5
USE_MIRRORING = True
PREPROCESS_WORKERS = 2
EXPORT_WORKERS = 2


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
        self.input_path = input_path
        self.output_path = output_path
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
            model_class.predictor.initialize_from_trained_model_folder(
                model_folder,
                use_folds=(0,),
                checkpoint_name="checkpoint_final.pth",
            )
            model_class.initialized_model_folder = model_folder

    def prediction(self) -> None:
        type(self).predictor.predict_from_files(
            join(nnUNet_raw, self.input_path, "ImagesTs"),
            join(nnUNet_raw, self.output_path),
            save_probabilities=True,
            overwrite=True,
            num_processes_preprocessing=PREPROCESS_WORKERS,
            num_processes_segmentation_export=EXPORT_WORKERS,
            folder_with_segs_from_prev_stage=None,
            num_parts=1,
            part_id=0,
        )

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
