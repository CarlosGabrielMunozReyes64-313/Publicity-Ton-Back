"""Modelos SQLAlchemy de la base principal (bloque 1).

- Scraper: `contacts`, `agent_services` (sin cambios).
- Usuarios registrados: `app_users` (acceso solo con aprobación del admin).
- Contactos empresariales: `company_contacts` (con lead_source y tags del módulo CRM).
- Auditoría del módulo CRM: `audit_events` (solo inserción).

La lista de exclusión (bloque 2) está en `app/models_optout.py`, con su propia base declarativa.
En PostgreSQL el DDL de `app_users` y `company_contacts` (restricciones, índices y triggers)
lo define `sql/postgres_schema.sql`; estos modelos lo reflejan columna por columna.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import TypeDecorator

from app.constants import LeadSource, MarketingStatus, UserRole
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


class TZDateTime(TypeDecorator):
    """`timestamptz` en PostgreSQL; en SQLite se guarda en UTC sin zona. Siempre devuelve UTC."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value, dialect):  # type: ignore[override]
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        value = value.astimezone(timezone.utc)
        return value.replace(tzinfo=None) if dialect.name == "sqlite" else value

    def process_result_value(self, value, dialect):  # type: ignore[override]
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


# JSON portable: jsonb en PostgreSQL, JSON (texto) en SQLite
JsonType = JSON().with_variant(JSONB(), "postgresql")


def str_enum(enum_cls: type[enum.Enum], *, length: int, constraint: str) -> Enum:
    """Enum guardado como VARCHAR + CHECK (más fácil de ampliar que un ENUM nativo)."""
    return Enum(
        enum_cls,
        native_enum=False,
        create_constraint=True,
        length=length,
        name=constraint,
        values_callable=lambda members: [member.value for member in members],
        validate_strings=True,
    )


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
    # Módulo CRM: el correo/teléfono (o su empresa) está en la lista de exclusión publicitaria.
    # Se marca al registrar la baja y se excluye de las exportaciones salvo que se pida.
    suppressed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    suppressed_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # Clasificación de prospectos (app/core/classify.py): país ISO-2 (o HISP), sector del negocio,
    # nivel del perfil Parze (A/B/C) y de dónde salió: "profile" (agente local), "inferred"
    # (deducido del dominio, el teléfono o la página) o "none". NULL = aún sin clasificar.
    country: Mapped[str | None] = mapped_column(String(8), nullable=True, index=True)
    sector: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    prospect_level: Mapped[str | None] = mapped_column(String(8), nullable=True)
    class_source: Mapped[str | None] = mapped_column(String(10), nullable=True)

    @property
    def is_suppressed(self) -> bool:
        return self.suppressed_at is not None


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


# =========================================================================== #
# BLOQUE 1 · Usuarios registrados y gestión de datos de la página
# =========================================================================== #
class AppUser(Base):
    """Cuenta de la página. Sin `is_approved = True` e `is_active = True` no hay acceso."""

    __tablename__ = "app_users"
    __table_args__ = (
        UniqueConstraint("email", name="uq_app_users_email"),
        CheckConstraint("NOT is_approved OR approved_at IS NOT NULL", name="ck_app_users_approval"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    full_name: Mapped[str] = mapped_column(String(150), nullable=False)
    email: Mapped[str] = mapped_column(String(254), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[UserRole] = mapped_column(
        str_enum(UserRole, length=16, constraint="ck_app_users_role"), nullable=False, default=UserRole.VIEWER
    )
    is_approved: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    approved_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("app_users.id", ondelete="SET NULL"), nullable=True
    )
    approved_at: Mapped[datetime | None] = mapped_column(TZDateTime(), nullable=True)
    token_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_login_at: Mapped[datetime | None] = mapped_column(TZDateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(TZDateTime(), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(TZDateTime(), nullable=False, default=utcnow, onupdate=utcnow)

    @property
    def can_access(self) -> bool:
        return bool(self.is_approved and self.is_active)

    @property
    def status(self) -> str:
        if not self.is_approved:
            return "pending"
        return "active" if self.is_active else "disabled"

    def __repr__(self) -> str:  # pragma: no cover - depuración
        return f"<AppUser {self.email} role={self.role.value} status={self.status}>"


class CompanyContact(Base):
    """Empresa/contacto gestionado en la app. Una fila por NIT."""

    __tablename__ = "company_contacts"
    __table_args__ = (
        UniqueConstraint("nit", name="uq_company_contacts_nit"),
        CheckConstraint(
            "corporate_email IS NOT NULL OR phone_number IS NOT NULL", name="ck_company_contacts_channel"
        ),
        Index("ix_company_contacts_email", "corporate_email"),
        Index("ix_company_contacts_status", "marketing_status"),
        Index("ix_company_contacts_created_by", "created_by"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    company_name: Mapped[str] = mapped_column(String(200), nullable=False)
    nit: Mapped[str | None] = mapped_column(String(20), nullable=True)
    nit_dv: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    corporate_email: Mapped[str | None] = mapped_column(String(254), nullable=True)
    phone_number: Mapped[str | None] = mapped_column(String(20), nullable=True)
    secondary_phone: Mapped[str | None] = mapped_column(String(20), nullable=True)
    contact_name: Mapped[str | None] = mapped_column(String(150), nullable=True)
    role_title: Mapped[str | None] = mapped_column(String(120), nullable=True)
    industry: Mapped[str | None] = mapped_column(String(120), nullable=True)
    city: Mapped[str | None] = mapped_column(String(120), nullable=True)
    country: Mapped[str] = mapped_column(String(2), nullable=False, default="CO")
    website: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    marketing_status: Mapped[MarketingStatus] = mapped_column(
        str_enum(MarketingStatus, length=16, constraint="ck_company_contacts_status"),
        nullable=False,
        default=MarketingStatus.ACTIVE,
    )
    # Campos del módulo CRM
    lead_source: Mapped[str] = mapped_column(
        String(30), nullable=False, default=LeadSource.MANUAL.value, server_default=text("'MANUAL'")
    )
    tags: Mapped[list[str]] = mapped_column(JsonType, nullable=False, default=list, server_default=text("'[]'"))
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("app_users.id", ondelete="SET NULL"), nullable=True
    )
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("app_users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(TZDateTime(), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(TZDateTime(), nullable=False, default=utcnow, onupdate=utcnow)

    @property
    def nit_formatted(self) -> str | None:
        from app.core.nit import format_nit

        return format_nit(self.nit, self.nit_dv)


# =========================================================================== #
# Módulo CRM · bitácora de auditoría (solo inserción; en PostgreSQL lo garantiza un trigger)
# =========================================================================== #
class AuditEvent(Base):
    __tablename__ = "audit_events"
    __table_args__ = (
        Index("ix_audit_events_occurred_at", "occurred_at"),
        Index("ix_audit_events_action", "action"),
        Index("ix_audit_events_entity", "entity_type", "entity_id"),
    )

    # BIGINT en PostgreSQL; INTEGER en SQLite (solo así es autoincremental)
    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    occurred_at: Mapped[datetime] = mapped_column(TZDateTime(), nullable=False, default=utcnow)
    actor_type: Mapped[str] = mapped_column(String(20), nullable=False)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, nullable=True)
    actor_label: Mapped[str | None] = mapped_column(String(254), nullable=True)
    action: Mapped[str] = mapped_column(String(60), nullable=False)
    entity_type: Mapped[str | None] = mapped_column(String(40), nullable=True)
    entity_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    summary: Mapped[str | None] = mapped_column(String(500), nullable=True)
    details: Mapped[dict | None] = mapped_column(JsonType, nullable=True)
    ip_address: Mapped[str | None] = mapped_column(String(45), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(512), nullable=True)
    request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
