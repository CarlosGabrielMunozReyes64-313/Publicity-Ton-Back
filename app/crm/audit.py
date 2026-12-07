"""Bitácora de auditoría del módulo CRM (`audit_events`).

Cada operación sensible deja un registro con quién la hizo, sobre qué, cuándo y desde dónde
(IP, User-Agent e id de petición). En PostgreSQL un trigger impide modificar o borrar registros.
Cada evento también aparece en la terminal en tiempo real con la categoría `audit`.

Acciones registradas (campo `action`):
    auth.login · auth.login_failed · auth.access_requested · auth.password_changed · auth.bootstrap_admin
    user.create · user.approve · user.deactivate · user.activate · user.role_change ·
    user.reset_password · user.reject · user.admin_enabled
    company_contact.create · company_contact.update · company_contact.delete
    suppression.create · suppression.import · suppression.delete · suppression.resync
    ingest.blocked · scrape.blocked · contacts.purge_suppressed
    crm.import (CLI: datos traídos de la base del antiguo microservicio CRM)
    services.export · services.import (configuración de los agentes; nunca se guardan las claves)
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum
from typing import Any

from sqlalchemy.orm import Session

from app.core.logbus import get_logger
from app.crm.context import current_request

log = get_logger("audit")

ACTOR_TYPES = ("user", "admin_key", "webhook_key", "signed_webhook", "unsubscribe_link", "system", "cli")


@dataclass(frozen=True)
class Actor:
    type: str
    id: uuid.UUID | None = None
    label: str | None = None

    @classmethod
    def user(cls, user: Any) -> "Actor":
        return cls("user", getattr(user, "id", None), getattr(user, "email", None))

    @classmethod
    def system(cls, label: str = "sistema") -> "Actor":
        return cls("system", None, label)

    @classmethod
    def cli(cls, label: str = "CLI") -> "Actor":
        return cls("cli", None, label)

    @classmethod
    def admin_key(cls) -> "Actor":
        return cls("admin_key", None, "X-Admin-Key")

    @classmethod
    def webhook_key(cls, label: str = "X-API-Key") -> "Actor":
        return cls("webhook_key", None, label)

    @classmethod
    def signed_webhook(cls) -> "Actor":
        return cls("signed_webhook", None, "Webhook firmado (X-Signature)")

    @classmethod
    def unsubscribe_link(cls, email: str | None = None) -> "Actor":
        return cls("unsubscribe_link", None, email)


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (uuid.UUID, Enum)):
        return value.value if isinstance(value, Enum) else str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(v) for v in value]
    return str(value)


def build_event(
    action: str,
    *,
    actor: Actor,
    entity_type: str | None = None,
    entity_id: Any = None,
    summary: str | None = None,
    details: dict[str, Any] | None = None,
):  # type: ignore[no-untyped-def]
    from app.models import AuditEvent

    meta = current_request()
    if actor.type not in ACTOR_TYPES:
        raise ValueError(f"actor_type desconocido: {actor.type}")
    return AuditEvent(
        actor_type=actor.type,
        actor_id=actor.id,
        actor_label=(actor.label or None) and str(actor.label)[:254],
        action=action[:60],
        entity_type=entity_type[:40] if entity_type else None,
        entity_id=str(entity_id)[:64] if entity_id is not None else None,
        summary=summary[:500] if summary else None,
        details=_jsonable(details) if details else None,
        ip_address=meta.ip if meta else None,
        user_agent=meta.user_agent if meta else None,
        request_id=meta.request_id if meta else None,
    )


def _emit_log(action: str, actor: Actor, summary: str | None) -> None:
    who = actor.label or actor.type
    log.info("%s · %s%s", action, who, f" · {summary}" if summary else "")


def add_event(db: Session, action: str, *, actor: Actor, **kwargs: Any) -> None:
    """Añade el evento a la sesión: se guarda en la MISMA transacción que la operación auditada."""
    db.add(build_event(action, actor=actor, **kwargs))
    _emit_log(action, actor, kwargs.get("summary"))


def record_now(action: str, *, actor: Actor, **kwargs: Any) -> bool:
    """Guarda el evento en su propia transacción (para operaciones ya confirmadas o fallidas).

    Un fallo al escribir la bitácora no deshace la operación: se registra como ERROR en la terminal.
    """
    from app.database import SessionLocal

    try:
        with SessionLocal() as db:
            db.add(build_event(action, actor=actor, **kwargs))
            db.commit()
    except Exception:  # pragma: no cover - base caída
        log.exception("No se pudo guardar el evento de auditoría %s", action)
        return False
    _emit_log(action, actor, kwargs.get("summary"))
    return True
