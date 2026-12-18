"""Tablas del módulo de envíos (se crean solas con `init_db`)."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import JSON, BigInteger, Boolean, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.models import UTCDateTime


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class EnrollmentStatus:
    ACTIVE = "active"  # tiene un paso listo para enviar
    WAITING = "waiting"  # se envió un paso; espera clic o que pasen los días sin respuesta
    FINISHED = "finished"  # la ruta terminó para este contacto
    UNSUBSCRIBED = "unsubscribed"  # se dio de baja (o ya estaba en la lista de exclusión)
    BOUNCED = "bounced"  # el servidor rechazó la dirección
    ALL = (ACTIVE, WAITING, FINISHED, UNSUBSCRIBED, BOUNCED)
    OPEN = (ACTIVE, WAITING)


class EventKind:
    SENT = "sent"
    CLICK = "click"
    NO_ACTION = "no_action"  # pasaron los días de espera sin clic
    FINISHED = "finished"
    UNSUBSCRIBED = "unsubscribed"
    BOUNCED = "bounced"
    ERROR = "error"  # fallo del buzón (se reintenta)
    REPLIED = "replied"  # contestó escribiendo un correo (lo detecta el lector de la bandeja)
    AUTO_REPLY = "auto_reply"  # respuesta automática (fuera de la oficina…): no detiene la ruta
    CHAT = "chat"  # escribió por WhatsApp o Telegram (desde el enlace del correo o por su teléfono)
    ALL = (SENT, CLICK, NO_ACTION, FINISHED, UNSUBSCRIBED, BOUNCED, ERROR, REPLIED, AUTO_REPLY, CHAT)


class MailSettings(Base):
    """Fila única (id=1): interruptor general del motor."""

    __tablename__ = "mail_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, onupdate=utcnow, nullable=False)


class MailSender(Base):
    """Buzón que envía (cuenta SMTP)."""

    __tablename__ = "mail_senders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    from_email: Mapped[str] = mapped_column(String(254), nullable=False)
    from_name: Mapped[str] = mapped_column(String(120), default="", nullable=False)
    reply_to: Mapped[str | None] = mapped_column(String(254), nullable=True)
    smtp_host: Mapped[str] = mapped_column(String(255), nullable=False)
    smtp_port: Mapped[int] = mapped_column(Integer, default=587, nullable=False)
    smtp_security: Mapped[str] = mapped_column(String(10), default="starttls", nullable=False)  # starttls|ssl|none
    smtp_username: Mapped[str | None] = mapped_column(String(254), nullable=True)
    smtp_password: Mapped[str | None] = mapped_column(String(512), nullable=True)
    daily_limit: Mapped[int] = mapped_column(Integer, default=50, nullable=False)  # últimas 24 h
    interval_seconds: Mapped[int] = mapped_column(Integer, default=90, nullable=False)  # pausa entre correos
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    last_sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    paused_until: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, nullable=False)
    # Lector de la bandeja (IMAP): usa el mismo usuario y contraseña del SMTP
    imap_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    imap_host: Mapped[str | None] = mapped_column(String(255), nullable=True)  # vacío = se deduce del SMTP
    imap_port: Mapped[int] = mapped_column(Integer, default=993, nullable=False)
    imap_folder: Mapped[str] = mapped_column(String(120), default="INBOX", nullable=False)
    imap_last_uid: Mapped[int | None] = mapped_column(BigInteger, nullable=True)  # último mensaje leído
    imap_uidvalidity: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    imap_checked_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    imap_error: Mapped[str | None] = mapped_column(String(500), nullable=True)


class MailRoute(Base):
    """Ruta: a quién (sector, países, niveles), desde qué buzones, en qué horario y con qué pasos.

    `steps` es una lista JSON de pasos:
        {"key": "p1", "name": "Presentación", "subject": "…", "body": "…",
         "buttons": [{"key": "si", "label": "Sí, quiero saber más", "outcome": "interested",
                      "next": "p2" | null, "thanks": "¡Gracias! …"}],
         "wait_days": 4, "no_action_next": "p3" | null}
    El primer paso de la lista es el inicial. `next = null` termina la ruta.
    """

    __tablename__ = "mail_routes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    priority: Mapped[int] = mapped_column(Integer, default=100, nullable=False)  # menor = primero
    sector: Mapped[str | None] = mapped_column(String(40), nullable=True)  # None = todos los sectores
    countries: Mapped[list] = mapped_column(JSON, default=list, nullable=False)  # [] = todos
    levels: Mapped[list] = mapped_column(JSON, default=list, nullable=False)  # A, B, C, SIN (sin nivel)
    sender_ids: Mapped[list] = mapped_column(JSON, default=list, nullable=False)  # [] = todos los buzones
    timezone: Mapped[str] = mapped_column(String(64), default="America/Bogota", nullable=False)
    start_hour: Mapped[int] = mapped_column(Integer, default=8, nullable=False)
    end_hour: Mapped[int] = mapped_column(Integer, default=18, nullable=False)
    weekdays_only: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    physical_address: Mapped[str] = mapped_column(String(300), default="", nullable=False)
    chat_links: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)  # enlaces de WhatsApp/Telegram
    language: Mapped[str] = mapped_column(String(5), default="es", nullable=False)  # pie, páginas y chat: es | en
    steps: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, onupdate=utcnow, nullable=False)


class MailEnrollment(Base):
    """Un correo dentro de una ruta. Cada dirección entra en una sola ruta, una sola vez."""

    __tablename__ = "mail_enrollments"
    __table_args__ = (Index("ix_mail_enrollments_due", "status", "next_action_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    route_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    email: Mapped[str] = mapped_column(String(254), nullable=False, unique=True)
    contact_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sender_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    step_key: Mapped[str | None] = mapped_column(String(40), nullable=True)  # paso actual / último enviado
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    next_action_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    last_sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    outcome: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    steps_sent: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, onupdate=utcnow, nullable=False)


class MailEvent(Base):
    """Registro de todo lo que pasó: envíos, clics, bajas, rebotes y errores."""

    __tablename__ = "mail_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    enrollment_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    route_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    sender_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    step_key: Mapped[str | None] = mapped_column(String(40), nullable=True)
    email: Mapped[str | None] = mapped_column(String(254), nullable=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow, nullable=False, index=True)
    # Message-ID del correo enviado (sent) o recibido (replied, auto_reply, bounced desde la bandeja):
    # empareja las respuestas por In-Reply-To/References y evita procesar dos veces el mismo correo.
    message_id: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
