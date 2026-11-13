import re
from datetime import date, datetime
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator

class SeriesClassificationInput(BaseModel):
    """人工修改序列分类。原始元数据不被覆盖，仅更新人工判定字段。"""
    model_config = ConfigDict(extra="forbid")
    series_type: Literal["T2WI", "DWI", "ADC", "CT", "PET", "other", "MRI"] | None = None
    modality: Literal["MRI", "CT", "PET"] | None = None


class NiftiIntensityInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    space: Literal['ct_hu', 'ct_raw', 'pet_raw', 'pet_scaled', 'pet_bqml', 'pet_suvbw']
    slope: float = Field(default=1, gt=0)
    intercept: float = 0


