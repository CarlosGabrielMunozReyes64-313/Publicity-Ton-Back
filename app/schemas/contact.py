from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict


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
