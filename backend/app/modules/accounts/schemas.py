from datetime import date, datetime
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator

Role = Literal["doctor", "admin"]

def password_policy(value: str):
    if len(value) < 6 or len(value) > 128:
        raise ValueError("密码须为 6–128 位")
    return value


class LoginInput(BaseModel):
    username: str = Field(min_length=1, max_length=32)
    password: str = Field(min_length=1, max_length=128)

    @field_validator("username")
    @classmethod
    def normalize(cls, value):
        return value.strip().lower()


class PasswordInput(BaseModel):
    old_password: str = Field(min_length=1, max_length=128)
    new_password: str
    _policy = field_validator("new_password")(password_policy)


class UserOutput(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    username: str
    display_name: str
    department: str
    facility: str
    roles: list[Role]
    active: bool
    must_change_password: bool
    last_login_at: datetime | None
    created_at: datetime


class DoctorInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(pattern=r"^[a-z][a-z0-9_.-]{2,31}$")
    display_name: str = Field(min_length=1, max_length=50)
    department: str = Field(min_length=1, max_length=80)
    facility: str = Field(default="", max_length=150)
    temporary_password: str = Field(max_length=128)
    _policy = field_validator("temporary_password")(password_policy)

    @field_validator("username", "display_name", "department", "facility", mode="before")
    @classmethod
    def trim(cls, value, info):
        if not isinstance(value, str):
            return value
        value = value.strip()
        if any(ord(char) < 32 for char in value):
            raise ValueError("账号、姓名、科室和医疗机构不能包含换行或控制字符")
        return value.lower() if info.field_name == "username" else value


class ProfileInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    display_name: str = Field(min_length=1, max_length=50)
    department: str = Field(min_length=1, max_length=80)
    facility: str = Field(default="", max_length=150)

    @field_validator("display_name", "department", "facility")
    @classmethod
    def plain_text(cls, value):
        if any(ord(char) < 32 for char in value):
            raise ValueError("账号资料不能包含换行或控制字符")
        return value


class DoctorImportInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content: str = Field(min_length=1, max_length=10 * 1024 * 1024)


class DoctorImportBatchInput(DoctorImportInput):
    line_offset: int = Field(0, ge=0, le=10 * 1024 * 1024)


class DoctorStatusInput(BaseModel):
    """启用 / 停用医生账号。"""
    model_config = ConfigDict(extra="forbid")
    active: bool


class DoctorResetPasswordInput(BaseModel):
    """管理员重置医生密码。"""
    model_config = ConfigDict(extra="forbid")
    temporary_password: str = Field(max_length=128)
    _policy = field_validator("temporary_password")(password_policy)


