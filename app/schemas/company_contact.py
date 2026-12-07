"""Esquemas de contactos empresariales (company_contacts)."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.constants import LeadSource, MarketingStatus
from app.core.nit import NitError, format_nit, normalize_nit
from app.schemas.common import CountryCode, OptionalEmail, OptionalText, Phone, Tags, Website


class _ContactFields(BaseModel):
    company_name: str | None = Field(default=None, min_length=2, max_length=200, description="Nombre o razón social")
    nit: OptionalText = Field(default=None, max_length=24, description="Con o sin DV: 900.123.456-7 o 900123456")
    corporate_email: OptionalEmail = Field(default=None, max_length=254)
    phone_number: Phone = None
    secondary_phone: Phone = None
    contact_name: OptionalText = Field(default=None, max_length=150)
    role_title: OptionalText = Field(default=None, max_length=120, description="Cargo del contacto")
    industry: OptionalText = Field(default=None, max_length=120)
    city: OptionalText = Field(default=None, max_length=120)
    country: CountryCode = Field(default=None, description="Código ISO de 2 letras (por defecto CO)")
    website: Website = None
    notes: OptionalText = Field(default=None, max_length=10_000)
    marketing_status: MarketingStatus | None = None
    # Módulo CRM
    lead_source: LeadSource | None = Field(
        default=None, description="MANUAL, WEB_FORM, CSV_IMPORT, SCRAPING, API, REFERRAL, EVENT u OTHER"
    )
    tags: Tags = Field(default=None, description="Etiquetas (lista o texto separado por comas)")


class CompanyContactCreate(_ContactFields):
    company_name: str = Field(min_length=2, max_length=200, description="Nombre o razón social")
    country: CountryCode = Field(default="CO", description="Código ISO de 2 letras")

    # Calculados por el validador a partir de `nit`
    nit_base: str | None = Field(default=None, exclude=True)
    nit_dv: int | None = Field(default=None, exclude=True)

    @model_validator(mode="after")
    def _check(self) -> CompanyContactCreate:
        self.company_name = self.company_name.strip()
        if not self.corporate_email and not self.phone_number:
            raise ValueError("Indica al menos el correo de la empresa o el teléfono principal")
        try:
            self.nit_base, self.nit_dv = normalize_nit(self.nit, self.country or "CO")
        except NitError as exc:
            raise ValueError(str(exc)) from exc
        return self


class CompanyContactUpdate(_ContactFields):
    """Actualización parcial: solo se cambian los campos enviados (null borra los opcionales)."""


class CompanyContactOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    company_name: str
    nit: str | None
    nit_dv: int | None
    nit_formatted: str | None = Field(description="NIT con DV, ej. 900123456-7")
    corporate_email: str | None
    phone_number: str | None
    secondary_phone: str | None
    contact_name: str | None
    role_title: str | None
    industry: str | None
    city: str | None
    country: str
    website: str | None
    notes: str | None
    marketing_status: MarketingStatus
    lead_source: str = "MANUAL"
    tags: list[str] = Field(default_factory=list)
    created_by: uuid.UUID | None
    updated_by: uuid.UUID | None
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="before")
    @classmethod
    def _formatted(cls, data):  # type: ignore[no-untyped-def]
        if not isinstance(data, dict) and hasattr(data, "nit"):
            return data  # from_attributes: CompanyContact.nit_formatted ya existe
        if isinstance(data, dict) and "nit_formatted" not in data:
            data = {**data, "nit_formatted": format_nit(data.get("nit"), data.get("nit_dv"))}
        return data


class CompanyContactPage(BaseModel):
    items: list[CompanyContactOut]
    total: int
    page: int
    page_size: int
    pages: int


class EligibilityOut(BaseModel):
    contact_id: uuid.UUID
    can_send: bool
    reason: str = Field(description="OK · NO_EMAIL · EMAIL_EXCLUDED · NIT_EXCLUDED · STATUS_UNSUBSCRIBED · STATUS_BOUNCED")
    message: str
    excluded_since: datetime | None = None
