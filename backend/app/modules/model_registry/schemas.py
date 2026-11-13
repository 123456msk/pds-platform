import re
from datetime import date, datetime
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator

Modality = Literal["MRI", "T2WI", "DWI", "ADC", "PSMA PET", "CT", "PSMA PET/CT"]

class ModelVersionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=80)
    version: str = Field(min_length=1, max_length=40)
    modality: Modality
    stage: Literal["staging", "production", "retired"] = "staging"
    metrics: dict[str, float] = Field(default_factory=dict)
    checksum: str = Field("", max_length=64)

    @field_validator("name", "version", "checksum", mode="before")
    @classmethod
    def trim(cls, value):
        return value.strip() if isinstance(value, str) else value

    @field_validator("name")
    @classmethod
    def name_value(cls, value):
        if not value:
            raise ValueError("模型名称不能为空")
        return value

    @field_validator("version")
    @classmethod
    def version_value(cls, value):
        if not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z._-]{0,39}", value):
            raise ValueError("版本号只能包含字母、数字、点、下划线和短横线")
        return value

    @field_validator("metrics")
    @classmethod
    def metrics_value(cls, value):
        if len(value) > 20:
            raise ValueError("评估指标最多 20 项")
        for key, item in value.items():
            if not re.fullmatch(r"[a-z][a-z0-9_.-]{0,31}", key):
                raise ValueError("指标名需以小写字母开头，仅含字母、数字、点、下划线和短横线")
            if not 0 <= item <= 1:
                raise ValueError("指标取值应在 0 到 1 之间")
        return value


