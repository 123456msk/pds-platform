"""Versioned algorithm boundaries. Providers do not import HTTP or ORM code."""
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Protocol

from .artifacts import VerifiedArtifacts

ZONES = ("wg", "pz", "tz")
ZONE_LABELS = {"wg": "完整前列腺", "pz": "外周带", "tz": "移行带（内周带）"}
# 存储文件命名：模态前缀（t2w 序列在文件名中统一为 mri）
FILE_PREFIX = {"t2w": "mri", "ct": "ct", "pet": "pet", "dwi": "dwi", "adc": "adc"}


def mask_filename(kind: str, zone: str) -> str:
    return f"{FILE_PREFIX[kind]}{zone}_mask.nii.gz"


class AnalysisError(RuntimeError):
    pass


class AnalysisCanceled(AnalysisError):
    pass


@dataclass(frozen=True)
class VolumeInput:
    series_id: int
    kind: str
    image: Path
    archive: Path | None = None
    metadata: dict = field(default_factory=dict)


@dataclass(frozen=True)
class RangeSelection:
    # Closed intervals in spatially sorted volume indices, not filename numbers.
    mri: tuple[int, int]
    ct: tuple[int, int]
    pet: tuple[int, int]
    provenance: dict


@dataclass(frozen=True)
class MaskSet:
    series_id: int
    kind: str
    image: Path
    masks: dict[str, Path]
    metadata: dict = field(default_factory=dict)


@dataclass
class PipelineContext:
    root: Path
    volumes: dict[str, VolumeInput]
    request: dict
    model_root: Path
    # 一次流程一个 JOB：root 是当前阶段 attempt 工作区，job_root 是 JOB 存储根。
    job_root: Path | None = None
    checkpoint: Callable[[], None] = lambda: None
    timeout_seconds: int = 14400
    progress: Callable[[str], None] = lambda stage: None
    model_identity: dict = field(default_factory=dict)
    verified_artifacts: VerifiedArtifacts = field(default_factory=dict)
    validated_masks: list[MaskSet] = field(default_factory=list)
    input_staging: Path | None = None

    @property
    def storage_root(self) -> Path:
        """产物相对路径的基准目录（单 JOB 模型为 JOB 根，旧任务为 attempt 根）。"""
        return self.job_root or self.root


class LocalizationProvider(Protocol):
    def locate(self, context: PipelineContext) -> RangeSelection: ...


class SegmentationProvider(Protocol):
    def segment(self, context: PipelineContext, ranges: RangeSelection) -> MaskSet: ...


class AlignmentProvider(Protocol):
    def align(self, context: PipelineContext, ranges: RangeSelection, source: MaskSet) -> list[MaskSet]: ...


class PredictionProvider(Protocol):
    def predict(self, context: PipelineContext, aligned: list[MaskSet]) -> dict: ...
