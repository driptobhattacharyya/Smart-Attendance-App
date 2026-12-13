from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints

from ..rbac.permissions import API_KEY_PERMISSIONS
from .webhooks import EVENT_TYPES


class ApiKeyIn(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    # Anything outside the closed set is a 422 here, before the service runs.
    permissions: list[Literal[API_KEY_PERMISSIONS]] = Field(min_length=1)  # type: ignore[valid-type]
    expires_at: AwareDatetime | None = None


class ApiKeyOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    prefix: str
    permissions: list[str]
    created_by: uuid.UUID
    created_at: datetime
    last_used_at: datetime | None
    expires_at: datetime | None
    revoked_at: datetime | None


class ApiKeyCreated(ApiKeyOut):
    token: str = Field(description="Shown only in this response; store it now.")


WebhookEvent = Literal[EVENT_TYPES]  # type: ignore[valid-type]
WebhookUrl = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2048)]


class WebhookIn(BaseModel):
    url: WebhookUrl
    events: list[WebhookEvent] = Field(min_length=1)


class WebhookUpdate(BaseModel):
    url: WebhookUrl | None = None
    events: list[WebhookEvent] | None = Field(default=None, min_length=1)
    active: bool | None = None


class WebhookOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    url: str
    events: list[str]
    active: bool
    disabled_reason: str | None
    consecutive_failures: int
    created_by: uuid.UUID
    created_at: datetime


class WebhookCreated(WebhookOut):
    secret: str = Field(description="Shown only in this response; store it now.")


class WebhookDeliveryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    event_id: uuid.UUID
    event_type: str
    status: str
    attempts: int
    next_attempt_at: datetime
    last_status: int | None
    last_error: str | None
    created_at: datetime
    delivered_at: datetime | None
