from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, model_validator


class ContactOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    email: str | None
    phone: str | None
    source_url: str | None
    service_origin: str
    batch_id: str | None
    extracted_by: str | None
    created_at: datetime
    suppressed: bool = False
    suppressed_at: datetime | None = None
    suppressed_reason: str | None = None
    # Clasificación: país ISO-2 (o HISP), sector, nivel Parze y origen ("profile" | "inferred" | "none")
    country: str | None = None
    sector: str | None = None
    prospect_level: str | None = None
    class_source: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _suppressed(cls, data):  # type: ignore[no-untyped-def]
        if not isinstance(data, dict) and hasattr(data, "suppressed_at"):
            return {
                "id": data.id, "email": data.email, "phone": data.phone, "source_url": data.source_url,
                "service_origin": data.service_origin, "batch_id": data.batch_id, "extracted_by": data.extracted_by,
                "created_at": data.created_at, "suppressed": data.suppressed_at is not None,
                "suppressed_at": data.suppressed_at, "suppressed_reason": data.suppressed_reason,
                "country": data.country, "sector": data.sector, "prospect_level": data.prospect_level,
                "class_source": data.class_source,
            }
        return data


class ContactPage(BaseModel):
    items: list[ContactOut]
    total: int
    page: int
    page_size: int
    pages: int


class StatsOut(BaseModel):
    total_contacts: int
    unique_emails: int
    unique_phones: int
    contacts_with_email: int
    contacts_with_phone: int
    contacts_with_both: int
    last_24h_contacts: int
    last_contact_at: datetime | None
    active_services: int
    available_services: int
    total_services: int
    exhausted_services: int
    by_origin: dict[str, int]
    by_extractor: dict[str, int]
    # Módulo CRM: contactos recolectados que están en la lista de exclusión (no se exportan)
    suppressed_contacts: int = 0
    optout_entries: int = 0
    # Clasificación por país y sector ("unknown" = sin clasificar)
    by_country: dict[str, int] = {}
    by_sector: dict[str, int] = {}
    classified_contacts: int = 0
    classification_pending: int = 0  # contactos antiguos que el servidor aún está clasificando
