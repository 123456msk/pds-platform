import os
from . import input_check as InputCheck
from . import image_processing as ImageProcessor
import torch
from . import helpers, nnunet as nnUnet_call
import SimpleITK as sitk
from MedProIO import Coregistrator
import numpy as np
import json
import warnings
import multiprocessing
from time import perf_counter
warnings.filterwarnings('ignore')
import logging
nnUNet_raw = os.path.join("nnUnet_paths", "nnUNet_raw")
progress = lambda stage: None

def segmentor_pipeline_operation(output_volume:str, pats:dict):
    segmentor = Segmentor()
    progress('MRI 全腺：准备 T2WI')
    started = perf_counter()
    segmentor.wg_model(pats)
    wg_completed = perf_counter()
    progress('MRI 分区：生成分区输入')
    segmentor.preparation_zones(input_patients=pats)
    zone_preparation_completed = perf_counter()
    segmentor.zones_model()
    zones_completed = perf_counter()
    progress('MRI 分割：后处理与空间恢复')
    segmentor.post_process_zones(output_patient_folder=output_volume, pats=pats)
    postprocess_completed = perf_counter()
    segmentor.saving()
    saving_completed = perf_counter()
    segmentor.clean_workspace()
    cleanup_completed = perf_counter()
    return {
        "whole_gland": round(wg_completed - started, 3),
        "zone_preparation": round(zone_preparation_completed - wg_completed, 3),
        "zones": round(zones_completed - zone_preparation_completed, 3),
        "postprocess": round(postprocess_completed - zones_completed, 3),
        "saving": round(saving_completed - postprocess_completed, 3),
        "cleanup": round(cleanup_completed - saving_completed, 3),
        "models": segmentor.model_timings,
    }

class Segmentor:
    def __init__(self):
        self.model_timings = {}
        self.pats_for_wg_inference = None
        self.pats_for_wg = None
        self.wg_dict_original = None
        self.wg_dict_resampled = None
        self.pats_for_zones = None
        self.zones_original = None
        self.zones_resampled = None

    @staticmethod
    def preparation_wg(input_patients:dict):
        pats_for_wg = helpers.initial_processing(input_patients)
        return pats_for_wg
    
    def wg_model(self, input_patients:dict):
        self.pats_for_wg = self.preparation_wg(input_patients = input_patients)
        wg_nn = nnUnet_call.WGNNUnet(input_path="Dataset016_WgSegmentationPNetAndPicai", output_path="OutcomesWG")
        wg_nn.prediction()
        self.model_timings['whole_gland'] = wg_nn.timings
        self.pats_for_wg_inference = wg_nn.return_paths(pats_for_wg=self.pats_for_wg)

    def preparation_zones(self, input_patients:dict):
        file_handling = helpers.ImageProcessorClass(base_output_path='Outputs', nnUNet_raw = nnUNet_raw)
        file_handling.process_images(self.pats_for_wg_inference, self.pats_for_wg, pats=input_patients)
        self.wg_dict_original, self.wg_dict_resampled = file_handling.get_paths()

    def zones_model(self):
        zones_nn = nnUnet_call.ZonesNNUnet(input_path="Dataset019_ProstateZonesSegmentationWgFilteredLessDilated", output_path="OutcomesZones")
        zones_nn.prediction()
        self.model_timings['zones'] = zones_nn.timings
        self.pats_for_zones = zones_nn.return_paths(pats_for_wg_inference=self.pats_for_wg_inference)
        logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
    
    def post_process_zones(self, output_patient_folder:str, pats:dict):
        zone_handling = helpers.ZoneProcessor(output_patient_folder)
        zone_handling.process_zones(self.pats_for_zones, pats)
        self.zones_original, self.zones_resampled = zone_handling.get_paths()
    
    def saving(self):
        helpers.outputs_saving(self.wg_dict_original, self.zones_original, self.wg_dict_resampled, self.zones_resampled)

    def clean_workspace(self):
        renduntant = helpers.DeleteRedundantfiles()
        renduntant.clean_workspace_wg(self.pats_for_wg_inference)
        renduntant.clean_workspace_zones(self.pats_for_zones)
        renduntant.clean_patients_directory(os.path.join(nnUNet_raw, os.path.join("Dataset016_WgSegmentationPNetAndPicai", "ImagesTs")),
                                            os.path.join(nnUNet_raw, os.path.join("Dataset019_ProstateZonesSegmentationWgFilteredLessDilated", "ImagesTs")))
