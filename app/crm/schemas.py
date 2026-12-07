"""Cuerpos de entrada de las rutas del CRM.

Aceptan los nombres del antiguo microservicio (camelCase: `fullName`, `currentPassword`…) y
también snake_case (`full_name`, `current_password`…).
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic.alias_generators import to_camel

from app.core.optout import clean_decline_reason
from app.crm.compat import CRM_SOURCES


class CamelModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="ignore")


def _reason(value: Any) -> str | None:
    try:
        return clean_decline_reason(value)
    except ValueError as exc:
        raise ValueError(str(exc)) from exc


# --------------------------------------------------------------------------- #
# Auth
# --------------------------------------------------------------------------- #
class CrmLoginIn(CamelModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=128)


class CrmChangePasswordIn(CamelModel):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=1, max_length=128)


class CrmRequestAccessIn(CamelModel):
    full_name: str = Field(min_length=2, max_length=150)
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=128)


# --------------------------------------------------------------------------- #
# Usuarios (admin)
# --------------------------------------------------------------------------- #
class CrmUserCreate(CamelModel):
    full_name: str = Field(min_length=2, max_length=150)
    email: str = Field(min_length=3, max_length=254)
    role: str = Field(default="OPERATOR", description="ADMIN, OPERATOR o VIEWER")
    password: str | None = Field(default=None, max_length=128, description="Si se omite, se genera una temporal")
    approve: bool = Field(default=True, description="false: la cuenta queda pendiente de aprobación")


class CrmRoleIn(CamelModel):
    role: str


class CrmApproveIn(CamelModel):
    role: str | None = None


# --------------------------------------------------------------------------- #
# Bajas (suppressions)
# --------------------------------------------------------------------------- #
class _DeclineCommon(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    email: str = Field(max_length=254)
    nit: str | None = Field(default=None, max_length=30)
    phone: str | None = Field(default=None, max_length=32, description="Extensión: también bloquea este teléfono")
    decline_reason: str | None = None
    campaign_reference: str | None = Field(default=None, max_length=150)

    @field_validator("decline_reason", mode="before")
    @classmethod
    def _decline_reason(cls, value: Any) -> str | None:
        return _reason(value)

    @field_validator("email", "nit", "phone", "campaign_reference", mode="before")
    @classmethod
    def _strip(cls, value: Any) -> Any:
        if isinstance(value, str):
            value = value.strip()
            return value or None
        return value


class ManualDeclineIn(_DeclineCommon):
    contact_id: uuid.UUID | None = None
    decline_source: str = Field(default="MANUAL_ADMIN", description="MANUAL_ADMIN o EXTERNAL_IMPORT")
    reason: str | None = Field(default=None, max_length=500, description="Motivo en texto libre (opcional)")
    notes: str | None = Field(default=None, max_length=10_000)

    @field_validator("decline_source", mode="before")
    @classmethod
    def _source(cls, value: Any) -> str:
        if value in (None, ""):
            return "MANUAL_ADMIN"
        value = str(value).strip().upper()
        if value not in ("MANUAL_ADMIN", "EXTERNAL_IMPORT"):
            raise ValueError("decline_source: usa MANUAL_ADMIN o EXTERNAL_IMPORT")
        return value


class WebhookDeclineIn(_DeclineCommon):
    pass


class PublicDeclineIn(BaseModel):
    model_config = ConfigDict(extra="ignore")
    decline_reason: str | None = None

    @field_validator("decline_reason", mode="before")
    @classmethod
    def _decline_reason(cls, value: Any) -> str | None:
        return _reason(value)


class CrmImportRecord(_DeclineCommon):
    declined_at: datetime | None = None


class CrmImportIn(BaseModel):
    records: list[Any] = Field(min_length=1, max_length=5000)


# --------------------------------------------------------------------------- #
# Elegibilidad y cumplimiento
# --------------------------------------------------------------------------- #
class EmailsIn(BaseModel):
    emails: list[str] = Field(min_length=1, max_length=5000)


__all__ = [
    "CRM_SOURCES",
    "CamelModel",
    "CrmApproveIn",
    "CrmChangePasswordIn",
    "CrmImportIn",
    "CrmImportRecord",
    "CrmLoginIn",
    "CrmRequestAccessIn",
    "CrmRoleIn",
    "CrmUserCreate",
    "EmailsIn",
    "ManualDeclineIn",
    "PublicDeclineIn",
    "WebhookDeclineIn",
]
