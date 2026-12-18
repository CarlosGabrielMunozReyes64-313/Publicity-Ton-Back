"""Tablas de los chats (se crean solas con `init_db`)."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import Boolean, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.config import settings
from app.database import Base
from app.models import UTCDateTime

# Bienvenida de la primera versión (con otra marca): se reemplaza sola por la actual
LEGACY_WELCOMES = (
    "¡Hola! Gracias por escribir a Parze. Ya recibimos tu mensaje y una persona del equipo te responde "
    "por aquí en breve.\n\n¿Quieres que te sigamos escribiendo por aquí con información de Parze? "
    "Responde SÍ. Si no quieres más mensajes, responde BAJA.",
)


def default_welcome() -> str:
    brand = settings.brand_name
    return (
        f"¡Hola! Gracias por escribir a {brand}. Ya recibimos tu mensaje y una persona del equipo te responde "
        f"por aquí en breve.\n\n¿Quieres que te sigamos escribiendo por aquí con información de {brand}? "
        "Responde SÍ. Si no quieres más mensajes, responde BAJA."
    )


def default_welcome_en() -> str:
    brand = settings.brand_name
    return (
        f"Hi! Thanks for reaching out to {brand}. We got your message and someone from our team will reply "
        f"here shortly.\n\nWould you like us to keep sending you {brand} updates here? Reply YES. "
        "If you don't want more messages, reply STOP."
    )


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class ChatChannel:
    WHATSAPP = "whatsapp"
    TELEGRAM = "telegram"
    ALL = (WHATSAPP, TELEGRAM)


class ChatSettings(Base):
    """Fila única (id=1): respuesta automática al primer mensaje."""

    __tablename__ = "chat_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    auto_reply: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    welcome_text: Mapped[str] = mapped_column(Text, default=default_welcome, nullable=False)
    welcome_text_en: Mapped[str | None] = mapped_column(Text, default=default_welcome_en, nullable=True)  # rutas en inglés
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, onupdate=utcnow, nullable=False)


class ChatContact(Base):
    """Persona que escribió por WhatsApp o Telegram (nunca se crea al revés)."""

    __tablename__ = "chat_contacts"
    __table_args__ = (UniqueConstraint("channel", "external_id", name="uq_chat_contacts_channel_external"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    channel: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    external_id: Mapped[str] = mapped_column(String(64), nullable=False)  # wa_id (dígitos) o chat_id de Telegram
    phone: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    enrollment_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)  # contacto de una ruta de correo
    email: Mapped[str | None] = mapped_column(String(254), nullable=True)
    ref_code: Mapped[str | None] = mapped_column(String(40), nullable=True)
    linked_by: Mapped[str | None] = mapped_column(String(16), nullable=True)  # code | phone
    language: Mapped[str | None] = mapped_column(String(5), nullable=True)  # es | en: el de su ruta o el que se detecta
    opted_in_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)  # aceptó más mensajes
    opted_out_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)  # pidió la baja
    last_inbound_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True, index=True)
    last_outbound_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    unread: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, onupdate=utcnow, nullable=False)


class ChatMessage(Base):
    __tablename__ = "chat_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    chat_contact_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    direction: Mapped[str] = mapped_column(String(3), nullable=False)  # in | out
    text: Mapped[str] = mapped_column(Text, default="", nullable=False)
    external_id: Mapped[str | None] = mapped_column(String(160), nullable=True, index=True)  # wamid / id de Telegram
    status: Mapped[str] = mapped_column(String(16), default="received", nullable=False)  # received | sent | failed
    error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    automatic: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, nullable=False, index=True)
