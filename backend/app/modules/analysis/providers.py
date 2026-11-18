"""Trusted provider registry. HTTP clients select inputs, never Python import paths."""
import importlib
import importlib.util
from dataclasses import dataclass, field
from app.core.config import Settings
from .artifacts import sha256, cached_sha256
from .contracts import AnalysisError


@dataclass(frozen=True)
class ProviderSpec:
    id: str
    version: str
    implementation: str
    artifacts: tuple[str, ...] = ()
    dependencies: tuple[str, ...] = ()
    name: str = ""
    description: str = ""
    required_ranges: tuple[str, ...] = ()
    configuration: dict = field(default_factory=dict)
    artifact_counts: dict[str, int] = field(default_factory=dict)
    nifti_intensities: dict[str, tuple[str, ...]] = field(default_factory=dict)
    spatial_contract: str = 'canonical-lpi-mm-v3'
    output_masks: tuple[str, ...] = ('wg', 'pz', 'tz')

    def create(self):
        module, symbol = self.implementation.split(':')
        return getattr(importlib.import_module(module), symbol)(**self.configuration)


BASE = 'app.modules.analysis.algorithms'
REGISTRY = {
    'localization': {'manual_slice_range_v1': ProviderSpec('manual_slice_range_v1', '3.0.0', BASE + '.localization.manual:ManualSliceRangeLocator', name='医生指定范围', description='按统一方向的标准影像记录范围', required_ranges=('mri_range', 'ct_range'))},
    'segmentation': {'nnunet_prostate_zones_v1': ProviderSpec('nnunet_prostate_zones_v1', '3.0.0', BASE + '.segmentation.provider:NnUNetProstateSegmenter',
        ('segmentation/**/checkpoint_final.pth', 'segmentation/**/plans.json', 'segmentation/**/dataset.json'), ('torch', 'nnunetv2', 'MedProIO'), name='前列腺 nnU-Net', description='输出完整前列腺、外周带、移行带三个 mask', artifact_counts={'segmentation/**/checkpoint_final.pth': 2})},
    'alignment': {'landmarks_and_mr_rigid_v1': ProviderSpec('landmarks_and_mr_rigid_v1', '3.0.0', BASE + '.alignment.provider:LandmarkAndMrAlignment', (), ('cv2',), name='多模态配准', description='MRI/CT 股骨头定位与三维空间映射', nifti_intensities={'ct': ('ct_hu', 'ct_raw'), 'pet': ('pet_raw', 'pet_scaled', 'pet_bqml', 'pet_suvbw')})},
    'prediction': {'pet_radiomics_gbdt_v1': ProviderSpec('pet_radiomics_gbdt_v1', '3.0.0', BASE + '.prediction.provider:PetRadiomicsGbdtPredictor',
        ('prediction/prostate_cancer_pipeline.pkl', 'prediction/radiomics_params.yaml'), ('radiomics', 'joblib', 'pandas', 'sklearn'), name='PET 影像组学 GBDT', description='结合 PET 分区特征、年龄及 PSA 进行预测',
        configuration={'pet_intensity_space': 'pet_raw'}, nifti_intensities={'pet': ('pet_raw', 'pet_scaled')})},
}


def configured(settings: Settings, selection: dict | None = None) -> dict[str, ProviderSpec]:
    selection = selection or {}
    if set(selection) - set(REGISTRY):
        raise AnalysisError('模型选择包含未知阶段')
    result = {}
    for stage, providers in REGISTRY.items():
        key = selection.get(stage) or getattr(settings, f'{stage}_provider')
        if key not in providers:
            raise AnalysisError(f'未登记的 {stage} 算法：{key}')
        result[stage] = providers[key]
    return result


def availability(settings: Settings, spec: ProviderSpec) -> list[str]:
    problems = []
    for module in spec.dependencies:
        if importlib.util.find_spec(module) is None:
            problems.append(f'当前 Python 环境缺少 {module}')
    for pattern in spec.artifacts:
        files = [p for p in settings.model_root.glob(pattern) if p.is_file()]
        expected = spec.artifact_counts.get(pattern)
        if not files or (expected is not None and len(files) != expected):
            problems.append(f'模型文件缺失或数量不符：{pattern}')
    return problems


def snapshot(settings: Settings, selection: dict | None = None, stages=None) -> dict:
    result = {}
    for stage, spec in configured(settings, selection).items():
        if stages is not None and stage not in stages:
            continue
        files = sorted({path for pattern in spec.artifacts for path in settings.model_root.glob(pattern)})
        result[stage] = {'id': spec.id, 'version': spec.version, 'configuration': spec.configuration,
            'spatial_contract': spec.spatial_contract, 'output_masks': spec.output_masks,
            'artifacts': {path.relative_to(settings.model_root).as_posix(): cached_sha256(path) for path in files}}
    return result


def resolve_snapshot(settings: Settings, recorded: dict, stages=None):
    result = {}
    for stage in (stages or REGISTRY):
        identity = recorded.get(stage, {})
        spec = REGISTRY[stage].get(identity.get('id'))
        if spec is None or spec.version != identity.get('version') or spec.configuration != identity.get('configuration', {}) or identity.get('spatial_contract') != spec.spatial_contract:
            raise AnalysisError(f'任务登记的 {stage} 算法版本已不可用，请重新提交')
        for relative, checksum in identity.get('artifacts', {}).items():
            path = (settings.model_root / relative).resolve()
            if not path.is_relative_to(settings.model_root.resolve()) or not path.is_file() or sha256(path) != checksum:
                raise AnalysisError(f'{stage} 模型文件发生变化，禁止使用新权重继续旧任务')
        result[stage] = spec.create()
    return result


STAGE_LABELS = {'localization': '前列腺范围定位', 'segmentation': 'T2W 分割', 'alignment': '跨模态对齐', 'prediction': '风险预测'}
def catalog(settings: Settings) -> list[dict]:
    stages = []
    for stage, choices in REGISTRY.items():
        options = []
        for spec in choices.values():
            problems = availability(settings, spec)
            options.append({'id': spec.id, 'name': spec.name or spec.id, 'description': spec.description, 'required_ranges': spec.required_ranges,
                'version': spec.version, 'ready': not problems, 'problems': problems})
        stages.append({'id': stage, 'name': STAGE_LABELS[stage],
            'default_id': getattr(settings, f'{stage}_provider'), 'options': options})
    return stages
