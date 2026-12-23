from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    StringConstraints,
    TypeAdapter,
    field_validator,
    model_validator,
)

# Trimmed, never empty (a blank value is a validation error; null clears it on update).
ExternalId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


class UserOut(BaseModel):
    """Never carries password_hash / mfa secrets."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    employee_code: str
    external_id: str | None
    email: str
    name: str
    phone: str | None
    status: str
    role_key: str
    manager_id: uuid.UUID | None
    department_id: uuid.UUID | None
    office_id: uuid.UUID | None
    last_login_at: datetime | None
    created_at: datetime


class OrgBrief(BaseModel):
    id: uuid.UUID
    name: str
    slug: str
    modules: dict[str, Any]


class OfficeBrief(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    latitude: float
    longitude: float
    radius_m: int
    timezone: str


class MeOut(UserOut):
    permissions: list[str]
    org: OrgBrief
    modules: dict[str, Any] = Field(default_factory=dict)
    office: OfficeBrief | None = None
    face_enrolled: bool = False
    consent_required: bool
    consent_version: int


class UserCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    email: EmailStr
    employee_code: str | None = Field(default=None, min_length=1, max_length=40)
    phone: str | None = Field(default=None, max_length=40)
    external_id: ExternalId | None = None
    role_key: str = Field(default="employee", max_length=40)
    manager_id: uuid.UUID | None = None
    department_id: uuid.UUID | None = None
    office_id: uuid.UUID | None = None


class UserUpdate(BaseModel):
    """Only fields present in the request change (null clears manager/department/office)."""

    name: str | None = Field(default=None, min_length=1, max_length=120)
    email: EmailStr | None = None
    employee_code: str | None = Field(default=None, min_length=1, max_length=40)
    phone: str | None = Field(default=None, max_length=40)
    external_id: ExternalId | None = None
    role_key: str | None = Field(default=None, max_length=40)
    manager_id: uuid.UUID | None = None
    department_id: uuid.UUID | None = None
    office_id: uuid.UUID | None = None


class MeUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    phone: str | None = Field(default=None, max_length=40)


class DepartmentIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)


class DepartmentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    created_at: datetime


UserStatus = Literal["active", "invited", "disabled"]


_EMAIL = TypeAdapter(EmailStr)
BulkText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
BulkCode = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)]


class BulkPerson(BaseModel):
    """One HRMS row. An omitted optional field leaves the stored value alone; null clears
    phone, department, office and manager."""

    external_id: ExternalId
    name: BulkText
    email: str = Field(max_length=320)
    employee_code: BulkCode | None = None
    phone: str | None = Field(default=None, max_length=40)
    department: BulkText | None = None
    office: BulkText | None = None
    manager_external_id: ExternalId | None = None
    role_key: str | None = Field(default=None, max_length=40)
    active: bool | None = None

    @field_validator("email")
    @classmethod
    def _email(cls, v: str) -> str:
        # A NUL is left for the row check in bulk._apply (a row error, not a failed request);
        # every other bad address is still a request-level 422.
        return v if "\x00" in v else _EMAIL.validate_python(v)


class BulkPeopleIn(BaseModel):
    send_invites: bool = False
    people: list[BulkPerson] = Field(max_length=200)

    @model_validator(mode="after")
    def _unique_external_ids(self) -> BulkPeopleIn:
        ids = [p.external_id for p in self.people]
        if len(set(ids)) != len(ids):
            raise ValueError("external_id must be unique within one request")
        return self


class BulkError(BaseModel):
    code: str
    message: str


class BulkResult(BaseModel):
    external_id: str
    status: Literal["created", "updated", "unchanged", "error"]
    user_id: uuid.UUID | None = None
    error: BulkError | None = None


class BulkPeopleOut(BaseModel):
    results: list[BulkResult]
