"""Modelos SQLAlchemy de la base de datos común."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, Index, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import TypeDecorator

from app.database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class UTCDateTime(TypeDecorator):
    """Guarda fechas en UTC (naive en SQLite) y las devuelve con tz=UTC."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value, dialect):  # type: ignore[override]
        if value is None:
            return None
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc).replace(tzinfo=None)
        return value

    def process_result_value(self, value, dialect):  # type: ignore[override]
        if value is None:
            return None
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


class Contact(Base):
    __tablename__ = "contacts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    email: Mapped[str | None] = mapped_column(String(320), nullable=True, index=True)
    phone: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    source_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    service_origin: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    batch_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    # Solo para el motor interno: servicio/extractor que validó el contacto (gemini, n8n, regex...)
    extracted_by: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, nullable=False, index=True)


# Red de seguridad a nivel de base de datos: nunca dos filas con la misma combinación (email, phone).
Index(
    "uq_contacts_email_phone",
    func.coalesce(Contact.email, ""),
    func.coalesce(Contact.phone, ""),
    unique=True,
)


class AgentService(Base):
    __tablename__ = "agent_services"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    service_type: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    endpoint_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    api_key: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    model_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    batch_size: Mapped[int] = mapped_column(Integer, default=10, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    daily_limit_reached: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    requests_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    # Campos operativos adicionales
    priority: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_requests: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    limit_reached_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    quota_date: Mapped[str | None] = mapped_column(String(10), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, onupdate=utcnow, nullable=False)
