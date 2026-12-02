"""Trusted provider registry. HTTP clients select inputs, never Python import paths."""
import importlib
import importlib.util
from dataclasses import dataclass, field, replace
from app.core.config import CENTROID_ALIGNMENT_PROVIDER, Settings
from .algorithms.segmentation.ct_provider import CT701_ARTIFACTS
from .artifacts import cached_sha256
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
CT_SEGMENTATION = 'ct_segmentation'
CT_SEGMENTER_ID = 'nnunet_ct701_prostate_v1'

REGISTRY = {
    'localization': {'manual_slice_range_v1': ProviderSpec('manual_slice_range_v1', '1.0.0', BASE + '.localization.manual:ManualSliceRangeLocator', name='医生指定范围', description='按统一方向的标准影像记录范围', required_ranges=('mri_range', 'ct_range'))},
    'segmentation': {'nnunet_prostate_zones_v1': ProviderSpec('nnunet_prostate_zones_v1', '1.0.0', BASE + '.segmentation.provider:NnUNetProstateSegmenter',
        ('segmentation/**/checkpoint_final.pth', 'segmentation/**/plans.json', 'segmentation/**/dataset.json'), ('torch', 'nnunetv2', 'MedProIO'), name='前列腺 nnU-Net', description='输出完整前列腺、外周带、移行带三个 mask', artifact_counts={'segmentation/**/checkpoint_final.pth': 2})},
    CT_SEGMENTATION: {CT_SEGMENTER_ID: ProviderSpec(CT_SEGMENTER_ID, '1.0.0', BASE + '.segmentation.ct_provider:Ct701ProstateSegmenter',
        CT701_ARTIFACTS, ('torch', 'nnunetv2', 'dynamic_network_architectures'), name='CT Dataset701',
        description='分割 CT 前列腺，计算用于质心对齐的三维质心', nifti_intensities={'ct': ('ct_hu', 'ct_raw')}, output_masks=('wg',))},
    'alignment': {
        CENTROID_ALIGNMENT_PROVIDER: ProviderSpec(CENTROID_ALIGNMENT_PROVIDER, '1.0.0',
            BASE + '.alignment.centroid:CentroidProstateAlignment', dependencies=('SimpleITK',),
            name='前列腺质心对齐', description='根据 MRI 和 CT 掩膜质心做三维平移，映射 MRI 掩膜')},
    'prediction': {'pet_radiomics_gbdt_v1': ProviderSpec('pet_radiomics_gbdt_v1', '1.0.0', BASE + '.prediction.provider:PetRadiomicsGbdtPredictor',
        ('prediction/prostate_cancer_pipeline.pkl', 'prediction/radiomics_params.yaml'), ('radiomics', 'joblib', 'pandas', 'sklearn'), name='PET 影像组学 GBDT', description='结合 PET 分区特征、年龄及 PSA 进行预测',
        configuration={'pet_intensity_space': 'pet_raw'}, nifti_intensities={'pet': ('pet_raw', 'pet_scaled')})},
}

# Prior releases are available only for execution of an immutable job snapshot.
_LANDMARK_ALIGNMENT = ProviderSpec('landmarks_and_mr_rigid_v1', '3.0.0',
    BASE + '.alignment.provider:LandmarkAndMrAlignment', (), ('cv2',), name='多模态配准',
    description='MRI/CT 股骨头定位与三维空间映射', required_ranges=('mri_range', 'ct_range'),
    nifti_intensities={'ct': ('ct_hu', 'ct_raw'), 'pet': ('pet_raw', 'pet_scaled', 'pet_bqml', 'pet_suvbw')})
_ARCHIVED = {('alignment', _LANDMARK_ALIGNMENT.id, _LANDMARK_ALIGNMENT.version): _LANDMARK_ALIGNMENT}
for _stage, _id in (('localization', 'manual_slice_range_v1'), ('segmentation', 'nnunet_prostate_zones_v1'),
                    ('prediction', 'pet_radiomics_gbdt_v1')):
    _ARCHIVED[_stage, _id, '3.0.0'] = replace(REGISTRY[_stage][_id], version='3.0.0')


def default_provider(settings: Settings, stage: str) -> str:
    if stage == CT_SEGMENTATION:
        return CT_SEGMENTER_ID
    provider = getattr(settings, f'{stage}_provider')
    if stage == 'alignment' and provider == _LANDMARK_ALIGNMENT.id:
        return CENTROID_ALIGNMENT_PROVIDER
    return provider


def configured(settings: Settings, selection: dict | None = None) -> dict[str, ProviderSpec]:
    selection = selection or {}
    if set(selection) - set(REGISTRY):
        raise AnalysisError('模型选择包含未知阶段')
    result = {}
    for stage, providers in REGISTRY.items():
        key = selection.get(stage) or default_provider(settings, stage)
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


def step_specs(stage: str, spec: ProviderSpec) -> tuple[ProviderSpec, ...]:
    if stage == 'segmentation':
        return spec, REGISTRY[CT_SEGMENTATION][CT_SEGMENTER_ID]
    return (spec,)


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


def equivalent_renamed_snapshot(settings, selection, recorded, stages):
    """Allow display-version renames only for the exact registered implementation and files."""
    specs = configured(settings, selection)
    for stage in stages:
        old = recorded.get(stage) or {}
        spec = specs[stage]
        if old.get('id') != spec.id:
            return False
        if old.get('version') != spec.version and (
                _ARCHIVED.get((stage, spec.id, old.get('version'))) != replace(spec, version=old.get('version'))):
            return False
        if availability(settings, spec):
            return False
    expected = snapshot(settings, selection, stages=stages)
    for stage in stages:
        old, current = recorded[stage], expected[stage]
        if any(old.get(key) != current[key] for key in ('configuration', 'spatial_contract', 'artifacts')):
            return False
        if tuple(old.get('output_masks') or ()) != tuple(current['output_masks']):
            return False
    return True


def resolve_snapshot(settings: Settings, recorded: dict, stages=None):
    result = {}
    for stage in (stages or REGISTRY):
        identity = recorded.get(stage, {})
        spec = REGISTRY[stage].get(identity.get('id'))
        if spec is None or spec.version != identity.get('version'):
            spec = _ARCHIVED.get((stage, identity.get('id'), identity.get('version')))
        if spec is None or spec.configuration != identity.get('configuration', {}) or identity.get('spatial_contract') != spec.spatial_contract:
            raise AnalysisError(f'任务登记的 {stage} 算法版本已不可用，请重新提交')
        for relative, checksum in identity.get('artifacts', {}).items():
            path = (settings.model_root / relative).resolve()
            if not path.is_relative_to(settings.model_root.resolve()) or not path.is_file() or cached_sha256(path) != checksum:
                raise AnalysisError(f'{stage} 模型文件发生变化，禁止使用新权重继续旧任务')
        result[stage] = spec.create()
    return result


STAGE_LABELS = {'localization': '前列腺范围定位', 'segmentation': '前列腺分割', 'alignment': '跨模态对齐', 'prediction': '风险预测'}
def catalog(settings: Settings) -> list[dict]:
    stages = []
    for stage, label in STAGE_LABELS.items():
        options = []
        for spec in REGISTRY[stage].values():
            problems = [problem for item in step_specs(stage, spec) for problem in availability(settings, item)]
            options.append({'id': spec.id, 'name': spec.name or spec.id, 'description': spec.description, 'required_ranges': spec.required_ranges,
                'version': spec.version, 'ready': not problems, 'problems': problems})
        stages.append({'id': stage, 'name': label,
            'default_id': default_provider(settings, stage), 'options': options})
    return stages
