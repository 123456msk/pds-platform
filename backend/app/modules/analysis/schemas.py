"""Public analysis inputs use zero-based, inclusive spatial slice ranges."""
from pydantic import BaseModel, ConfigDict, Field, model_validator


class SliceRange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: int = Field(ge=0, strict=True)
    end: int = Field(ge=0, strict=True)
    axis: int = Field(default=2, ge=0, le=2, strict=True)
    grid_id: str = Field(default='', max_length=64, pattern=r'^[a-f0-9]*$')

    @model_validator(mode="after")
    def ordered(self):
        if self.start > self.end:
            raise ValueError("起始切片不能大于结束切片")
        return self


class ClinicalInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    age: int | None = Field(default=None, ge=0, le=130, strict=True)
    psa: float | None = Field(default=None, ge=0)
    ft_psa: float | None = Field(default=None, ge=0, le=1, description="游离 PSA / 总 PSA 比值，填写 0–1")


class AnalysisInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    patient_id: int = Field(gt=0, strict=True)
    examination_id: int = Field(gt=0, strict=True)
    t2w_series_id: int = Field(gt=0, strict=True)
    ct_series_id: int = Field(gt=0, strict=True)
    pet_series_id: int = Field(gt=0, strict=True)
    dwi_series_id: int | None = Field(None, gt=0, strict=True)
    adc_series_id: int | None = Field(None, gt=0, strict=True)
    dwi_registration_volume: int | None = Field(None, ge=0, strict=True)
    mri_range: SliceRange | None = None
    ct_range: SliceRange | None = None
    clinical: ClinicalInput | None = None

    @model_validator(mode="after")
    def distinct(self):
        ids = [n for n in [self.t2w_series_id, self.ct_series_id, self.pet_series_id, self.dwi_series_id, self.adc_series_id] if n is not None]
        if len(ids) != len(set(ids)):
            raise ValueError("不同分析输入不能选择同一个序列")
        if self.dwi_registration_volume is not None and self.dwi_series_id is None:
            raise ValueError("选择 DWI 配准影像组前需先选择 DWI 序列")
        return self
