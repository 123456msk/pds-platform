"""Versioned algorithm boundaries. Providers do not import HTTP or ORM code."""
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Protocol

from .artifacts import VerifiedArtifacts

ZONES = ("wg", "pz", "tz")
ZONE_LABELS = {"wg": "完整前列腺", "pz": "外周带", "tz": "移行带（内周带）"}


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
    checkpoint: Callable[[], None] = lambda: None
    timeout_seconds: int = 14400
    progress: Callable[[str], None] = lambda stage: None
    model_identity: dict = field(default_factory=dict)
    verified_artifacts: VerifiedArtifacts = field(default_factory=dict)
    validated_masks: list[MaskSet] = field(default_factory=list)


class LocalizationProvider(Protocol):
    def locate(self, context: PipelineContext) -> RangeSelection: ...


class SegmentationProvider(Protocol):
    def segment(self, context: PipelineContext, ranges: RangeSelection) -> MaskSet: ...


class AlignmentProvider(Protocol):
    def align(self, context: PipelineContext, ranges: RangeSelection, source: MaskSet) -> list[MaskSet]: ...


class PredictionProvider(Protocol):
    def predict(self, context: PipelineContext, aligned: list[MaskSet]) -> dict: ...
