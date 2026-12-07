"""Esquemas de la lista global de exclusión (optout.excluded_contacts)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.constants import DeclineReason, OptoutSource
from app.core.nit import NitError
from app.core.optout import clean_optout_nit
from app.schemas.common import Email, OptionalText, Phone


class ExclusionCreate(BaseModel):
    email: Email
    nit: OptionalText = Field(
        default=None, max_length=24, description="Si se indica, se excluye a TODA la empresa (todos sus correos)"
    )
    reason: OptionalText = Field(default=None, max_length=500)
    source: Literal["manual", "import"] = Field(
        default="manual", description="Desde el panel: manual o import. Los demás orígenes tienen su propia ruta."
    )
    campaign_ref: OptionalText = Field(default=None, max_length=120)
    declined_at: datetime | None = Field(default=None, description="Cuándo declinó (por defecto: ahora)")
    notes: OptionalText = Field(default=None, max_length=10_000)
    decline_reason: DeclineReason | None = Field(
        default=None, description="Motivo codificado (módulo CRM): NO_INTERESA, CORREO_INCORRECTO, SPAM u OTRO"
    )
    phone: Phone = Field(default=None, description="Opcional: la ingesta también bloqueará este teléfono")

    @field_validator("nit")
    @classmethod
    def _nit(cls, value: str | None) -> str | None:
        try:
            return clean_optout_nit(value)
        except NitError as exc:
            raise ValueError(str(exc)) from exc


class WebhookExclusionIn(BaseModel):
    """Baja recibida de un sistema externo (n8n, proveedor de correo...)."""

    email: Email
    nit: OptionalText = Field(default=None, max_length=24)
    reason: OptionalText = Field(default=None, max_length=500)
    campaign_ref: OptionalText = Field(default=None, max_length=120)
    declined_at: datetime | None = None
    notes: OptionalText = Field(default=None, max_length=10_000)
    decline_reason: DeclineReason | None = None
    phone: Phone = None

    @field_validator("nit")
    @classmethod
    def _nit(cls, value: str | None) -> str | None:
        try:
            return clean_optout_nit(value)
        except NitError as exc:
            raise ValueError(str(exc)) from exc


class WebhookExclusionBatch(BaseModel):
    items: list[WebhookExclusionIn] = Field(min_length=1, max_length=5000)


class ExclusionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: str
    nit: str | None
    reason: str | None
    source: OptoutSource
    campaign_ref: str | None
    declined_at: datetime
    notes: str | None
    registered_by: uuid.UUID | None
    created_at: datetime
    # Módulo CRM
    decline_reason: str | None = None
    phone: str | None = None
    contact_id: uuid.UUID | None = None
    ip_address: str | None = None
    user_agent: str | None = None


class ExclusionResult(BaseModel):
    exclusion: ExclusionOut
    created: bool = Field(description="false si el correo ya estaba en la lista (no se duplica)")
    contacts_affected: int = Field(description="Contactos empresariales con ese correo/NIT, ya marcados 'unsubscribed'")
    scraped_contacts_flagged: int = Field(
        default=0, description="Contactos recolectados (scraper/webhook) marcados como excluidos"
    )


class ExclusionPage(BaseModel):
    items: list[ExclusionOut]
    total: int
    page: int
    page_size: int
    pages: int


class ImportIn(BaseModel):
    items: list[dict] = Field(
        min_length=1,
        description="Filas con email (obligatorio), nit, reason, campaign_ref, declined_at (AAAA-MM-DD) y notes",
    )


class ImportInvalidRow(BaseModel):
    row: int
    value: str | None
    error: str


class ImportOut(BaseModel):
    received: int
    inserted: int
    already_excluded: int
    duplicates_in_file: int
    invalid: list[ImportInvalidRow]
    contacts_affected: int
    scraped_contacts_flagged: int = 0


class CheckOut(BaseModel):
    email: str | None = Field(description="Correo normalizado (null si es inválido)")
    nit: str | None = None
    excluded: bool
    matched_by: Literal["email", "nit"] | None = None
    declined_at: datetime | None = None
    source: OptoutSource | None = None


class CheckBatchIn(BaseModel):
    emails: list[str] = Field(min_length=1, max_length=5000)


class CheckBatchOut(BaseModel):
    sendable: list[str] = Field(description="Correos válidos que NO están excluidos")
    excluded: list[str]
    invalid: list[str]


class DeleteExclusionIn(BaseModel):
    reason: str = Field(
        min_length=5,
        max_length=500,
        description="Obligatorio. Ej.: 'Registro por error' o 'El titular volvió a autorizar el 2026-12-01'",
    )


class ResyncOut(BaseModel):
    contacts_marked: int
    mode: Literal["database_triggers", "application"]
    scraped_contacts_flagged: int = Field(default=0, description="Contactos recolectados marcados como excluidos")
    scraped_contacts_cleared: int = Field(default=0, description="Contactos recolectados que dejaron de estar excluidos")


class UnsubscribeLinkIn(BaseModel):
    email: Email
    campaign_ref: OptionalText = Field(default=None, max_length=120)


class UnsubscribeLinkOut(BaseModel):
    url: str
    token: str
    enabled: bool = Field(description="false si OPTOUT_PUBLIC_UNSUBSCRIBE_ENABLED está desactivado")
    list_unsubscribe_header: str
    list_unsubscribe_post_header: str = "List-Unsubscribe=One-Click"
