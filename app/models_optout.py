"""Modelo de la lista global de exclusión publicitaria (bloque 2).

Vive en el esquema `optout` y usa su propia base declarativa (`OptoutBase`) y su propia
conexión (`optout_engine`), de modo que puede quedarse en la misma base PostgreSQL de
Railway (recomendado) o moverse a otra base con solo definir `OPTOUT_DATABASE_URL`.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Index, String, Text, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.constants import OptoutSource
from app.database import OPTOUT_SCHEMA, OptoutBase
from app.models import TZDateTime, str_enum, utcnow


class ExcludedContact(OptoutBase):
    """Persona/empresa que declinó recibir correos publicitarios.

    - `email` es único y se guarda en minúsculas: es la clave de la exclusión.
    - Si se indica `nit`, se excluye a TODA la empresa (todos sus correos).
    - Campos del módulo CRM (antes `unsubscribed_contacts`): `decline_reason` codificado,
      `ip_address` / `user_agent` (prueba legal), `contact_id` y un teléfono opcional que la
      ingesta (webhook y scraper) también bloquea.
    """

    __tablename__ = "excluded_contacts"
    __table_args__ = (
        UniqueConstraint("email", name="uq_excluded_contacts_email"),
        Index("ix_excluded_contacts_nit", "nit"),
        Index("ix_excluded_contacts_declined_at", "declined_at"),
        Index("ix_excluded_contacts_phone_key", "phone_key"),
        {"schema": OPTOUT_SCHEMA},
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    email: Mapped[str] = mapped_column(String(254), nullable=False)
    nit: Mapped[str | None] = mapped_column(String(20), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    source: Mapped[OptoutSource] = mapped_column(
        str_enum(OptoutSource, length=32, constraint="ck_excluded_contacts_source"),
        nullable=False,
        default=OptoutSource.MANUAL,
    )
    campaign_ref: Mapped[str | None] = mapped_column(String(120), nullable=True)
    declined_at: Mapped[datetime] = mapped_column(TZDateTime(), nullable=False, default=utcnow)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    # app_users.id de quien lo registró (sin FK: el bloque 2 puede estar en otra base)
    registered_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    # --- Módulo CRM ---
    decline_reason: Mapped[str | None] = mapped_column(String(30), nullable=True)
    phone: Mapped[str | None] = mapped_column(String(20), nullable=True)
    phone_key: Mapped[str | None] = mapped_column(String(15), nullable=True)
    contact_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    ip_address: Mapped[str | None] = mapped_column(String(45), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at: Mapped[datetime] = mapped_column(TZDateTime(), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(TZDateTime(), nullable=False, default=utcnow, onupdate=utcnow)
