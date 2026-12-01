import re
from datetime import date, datetime
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator

class PatientFields(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=50)
    sex: Literal["male", "female", "unknown"] = "unknown"
    age: int | None = Field(default=None, ge=0, le=130, strict=True)
    phone: str = Field("", max_length=24)
    notes: str = Field("", max_length=1000)

    @field_validator("name", "phone", "notes", mode="before")
    @classmethod
    def trim(cls, value):
        return value.strip() if isinstance(value, str) else value

    @field_validator("phone")
    @classmethod
    def phone_value(cls, value):
        if value and not re.fullmatch(r"[0-9+() -]{5,24}", value):
            raise ValueError("联系电话格式不正确")
        return value


class PatientInput(PatientFields):
    patient_number: str | None = Field(None, max_length=32)

    @field_validator("patient_number", mode="before")
    @classmethod
    def patient_number_value(cls, value):
        if value is None or not str(value).strip():
            return None
        value = str(value).strip().upper()
        if not re.fullmatch(r"[A-Z0-9][A-Z0-9_.-]{0,31}", value):
            raise ValueError("患者编号只能包含字母、数字、点、下划线和短横线")
        return value

class PatientUpdate(PatientFields):
    expected_revision: str = Field(pattern=r"^[0-9a-f]{64}$")


class DeleteInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: str = Field(pattern=r"^[0-9a-f]{64}$")


class ExaminationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    exam_date: date
    modalities: list[Literal["MRI", "T2WI", "DWI", "ADC", "PSMA PET", "CT", "PSMA PET/CT"]] = Field(default_factory=list, max_length=7)
    notes: str = Field("", max_length=2000)

    @field_validator("modalities")
    @classmethod
    def distinct_modalities(cls, value):
        return list(dict.fromkeys(value))

    @field_validator("notes", mode="before")
    @classmethod
    def trim(cls, value):
        return value.strip() if isinstance(value, str) else value


