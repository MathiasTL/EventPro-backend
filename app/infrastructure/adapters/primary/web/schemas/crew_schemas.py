"""Esquemas HTTP del módulo de elencos (RF-29)."""

from __future__ import annotations

from typing import Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.value_objects.service_category import ServiceCategory


class CrewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    leader_name: str = Field(min_length=1, max_length=120)
    phone: str = Field(min_length=1, max_length=20)
    service_category: ServiceCategory
    user_id: UUID | None = None
    is_active: bool = True


class CrewPatchRequest(BaseModel):
    """Campos opcionales de PATCH; None conserva el valor actual."""

    model_config = ConfigDict(extra="forbid")

    leader_name: str | None = Field(default=None, min_length=1, max_length=120)
    phone: str | None = Field(default=None, min_length=1, max_length=20)
    service_category: ServiceCategory | None = None
    user_id: UUID | None = None
    is_active: bool | None = None


class CrewResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    leader_name: str
    phone: str
    service_category: ServiceCategory
    user_id: UUID | None = None
    is_active: bool = True


class CrewListResponse(BaseModel):
    items: list[CrewResponse]
    total: int


class OperatorResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    user_id: UUID
    full_name: str
    email: str
    crew_id: UUID | None


class CrewAssignmentRequest(BaseModel):
    """``transit_interval_override_minutes`` y ``reason`` van juntos o no van."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    crew_id: UUID
    transit_interval_override_minutes: int | None = Field(default=None, ge=0, le=1440)
    reason: str | None = Field(default=None, min_length=1, max_length=500)

    @model_validator(mode="after")
    def _override_needs_reason(self) -> Self:
        if (self.transit_interval_override_minutes is None) != (self.reason is None):
            raise ValueError("transit_interval_override_minutes y reason van juntos")
        return self


class CrewAssignmentResponse(BaseModel):
    assignment_id: UUID
    event_id: UUID
    crew_id: UUID
    transit_interval_minutes: int
    transit_interval_overridden: bool
