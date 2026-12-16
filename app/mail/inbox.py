"""Lector de la bandeja de los buzones (IMAP).

Cada MAIL_IMAP_POLL_SECONDS revisa los buzones con «Leer respuestas» activo, sin marcar nada como
leído (abre la carpeta en solo lectura), y por cada correo nuevo:

- **Rebote** (aviso de «no se pudo entregar»): la dirección queda como rebotada y no se le vuelve a
  escribir. Cuenta para el freno de rebotes del buzón.
- **Respuesta automática** (fuera de la oficina, boletines): se anota y la ruta sigue igual.
- **Respuesta de una persona**: la ruta se detiene (nadie recibe un reenvío después de contestar) y
  se marca el resultado: interesado, no interesado u otra respuesta. Si pide que no le escriban
  más, además se registra la baja en la lista de exclusión.

Los correos se emparejan con el contacto por la cabecera In-Reply-To/References (aunque conteste
otra persona de la empresa) o, si no, por la dirección del remitente.
"""

from __future__ import annotations

import imaplib
import socket
import ssl
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.config import settings
from app.constants import OptoutSource
from app.core.logbus import get_logger
from app.core.normalizer import normalize_email
from app.core.optout import register_exclusion
from app.crm.audit import Actor
from app.database import SessionLocal, engine as db_engine, is_postgres, optout_session
from app.mail import engine, replies
from app.mail.models import EnrollmentStatus, EventKind, MailEnrollment, MailEvent, MailSender
from app.mail.sealing import unseal

log = get_logger("mail")

MAX_PER_POLL = 200  # correos por buzón y revisión (el resto, en la siguiente)
FETCH_BYTES = 262_144  # se leen los primeros 256 KB de cada correo: sobra para el texto y los avisos
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_PG_LOCK_KEY = 7_272_026_002  # una sola instancia lee las bandejas a la vez

KNOWN_IMAP_HOSTS = {
    "smtp.gmail.com": "imap.gmail.com",
    "smtp-relay.gmail.com": "imap.gmail.com",
    "smtp.googlemail.com": "imap.gmail.com",
    "smtp.office365.com": "outlook.office365.com",
    "smtp-mail.outlook.com": "outlook.office365.com",
    "smtp.zoho.com": "imap.zoho.com",
    "smtppro.zoho.com": "imappro.zoho.com",
    "smtp.mail.yahoo.com": "imap.mail.yahoo.com",
    "smtp.hostinger.com": "imap.hostinger.com",
}


class InboxError(Exception):
    """No se pudo leer la bandeja (conexión, usuario/contraseña, carpeta)."""


@dataclass(frozen=True)
class ImapConfig:
    host: str
    port: int
    username: str
    password: str
    folder: str = "INBOX"
    timeout: float = 30.0


@dataclass
class InboxState:
    last_poll_at: datetime | None = None
    last_error: str | None = None
    last_summary: dict = field(default_factory=dict)


state = InboxState()
_poll_lock = threading.Lock()


def imap_host_for(sender: MailSender) -> str:
    """Servidor IMAP del buzón: el que se escribió o el que corresponde a su SMTP."""
    if (sender.imap_host or "").strip():
        return sender.imap_host.strip()
    smtp_host = (sender.smtp_host or "").strip().lower()
    if smtp_host in KNOWN_IMAP_HOSTS:
        return KNOWN_IMAP_HOSTS[smtp_host]
    if smtp_host.startswith("smtp."):
        return "imap." + smtp_host[len("smtp."):]
    return smtp_host


def imap_config(sender: MailSender) -> ImapConfig:
    username = (sender.smtp_username or sender.from_email or "").strip()
    password = unseal(sender.smtp_password)
    if not password:
        raise InboxError("El buzón no tiene contraseña guardada: la bandeja usa la misma del SMTP")
    return ImapConfig(
        host=imap_host_for(sender),
        port=int(sender.imap_port or 993),
        username=username,
        password=password,
        folder=(sender.imap_folder or "INBOX").strip() or "INBOX",
    )


# --------------------------------------------------------------------------- #
# Conexión IMAP (se puede sustituir en las pruebas)
# --------------------------------------------------------------------------- #
def _connect(config: ImapConfig) -> imaplib.IMAP4:
    try:
        client = imaplib.IMAP4_SSL(config.host, config.port, ssl_context=ssl.create_default_context(), timeout=config.timeout)
    except (OSError, socket.timeout, ssl.SSLError, imaplib.IMAP4.error) as exc:
        raise InboxError(f"No se pudo conectar a {config.host}:{config.port}: {exc}") from exc
    try:
        client.login(config.username, config.password)
    except imaplib.IMAP4.error as exc:
        try:
            client.logout()
        except Exception:  # noqa: BLE001
            pass
        detail = exc.args[0].decode(errors="replace") if exc.args and isinstance(exc.args[0], bytes) else str(exc)
        raise InboxError(f"Usuario o contraseña IMAP rechazados ({config.username}): {detail}") from exc
    return client


connect = _connect


def _quote_folder(folder: str) -> str:
    return folder if folder.upper() == "INBOX" else '"' + folder.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _open(client: imaplib.IMAP4, folder: str) -> tuple[int | None, int]:
    """Abre la carpeta en solo lectura. Devuelve (UIDVALIDITY, número de mensajes)."""
    typ, data = client.select(_quote_folder(folder), readonly=True)
    if typ != "OK":
        raise InboxError(f"No se pudo abrir la carpeta «{folder}»")
    try:
        count = int((data or [b"0"])[0] or 0)
    except (TypeError, ValueError):
        count = 0
    _typ, validity = client.response("UIDVALIDITY")
    try:
        uidvalidity = int(validity[0]) if validity and validity[0] else None
    except (TypeError, ValueError):
        uidvalidity = None
    return uidvalidity, count


def check(config: ImapConfig) -> dict:
    """Prueba de conexión para el panel: entra, abre la carpeta y cuenta los mensajes."""
    client = connect(config)
    try:
        _validity, count = _open(client, config.folder)
    except (imaplib.IMAP4.error, OSError) as exc:
        raise InboxError(f"Error leyendo la carpeta «{config.folder}»: {exc}") from exc
    finally:
        _logout(client)
    return {"ok": True, "host": config.host, "folder": config.folder, "messages": count}


def _logout(client: imaplib.IMAP4) -> None:
    try:
        client.logout()
    except Exception:  # noqa: BLE001
        pass


def fetch_new(config: ImapConfig, last_uid: int | None, uidvalidity: int | None,
              since: datetime) -> tuple[list[tuple[int, bytes]], int | None]:
    """Correos nuevos desde `last_uid` (o desde la fecha `since` la primera vez)."""
    client = connect(config)
    try:
        current_validity, _count = _open(client, config.folder)
        if last_uid is None or uidvalidity is None or current_validity != uidvalidity:
            floor = 0
            criteria = ("SINCE", f"{since.day:02d}-{_MONTHS[since.month - 1]}-{since.year}")
        else:
            floor = int(last_uid)
            criteria = ("UID", f"{floor + 1}:*")
        typ, data = client.uid("SEARCH", None, *criteria)
        if typ != "OK":
            raise InboxError(f"El servidor no aceptó la búsqueda ({typ})")
        uids = sorted({int(x) for x in (data[0] or b"").split() if x.isdigit() and int(x) > floor})[:MAX_PER_POLL]
        messages: list[tuple[int, bytes]] = []
        for uid in uids:
            typ, parts = client.uid("FETCH", str(uid), f"(BODY.PEEK[]<0.{FETCH_BYTES}>)")
            if typ != "OK":
                continue
            raw = next((p[1] for p in parts or [] if isinstance(p, tuple) and len(p) > 1 and isinstance(p[1], bytes)), None)
            if raw:
                messages.append((uid, raw))
        return messages, current_validity
    except (imaplib.IMAP4.error, OSError) as exc:
        raise InboxError(f"Error leyendo la bandeja: {exc}") from exc
    finally:
        _logout(client)


# --------------------------------------------------------------------------- #
# Qué hacer con cada correo
# --------------------------------------------------------------------------- #
def _already_seen(db: Session, message_id: str | None) -> bool:
    if not message_id:
        return False
    return db.scalar(
        select(MailEvent.id)
        .where(MailEvent.message_id == message_id, MailEvent.kind != EventKind.SENT)
        .limit(1)
    ) is not None


def _enrollment_by_ids(db: Session, ids: list[str]) -> MailEnrollment | None:
    if not ids:
        return None
    enrollment_id = db.scalar(
        select(MailEvent.enrollment_id)
        .where(MailEvent.kind == EventKind.SENT, MailEvent.message_id.in_(ids[:50]), MailEvent.enrollment_id.is_not(None))
        .order_by(MailEvent.id.desc())
        .limit(1)
    )
    return db.get(MailEnrollment, enrollment_id) if enrollment_id else None


def _enrollment_by_email(db: Session, email: str | None) -> MailEnrollment | None:
    if not email:
        return None
    return db.scalars(select(MailEnrollment).where(MailEnrollment.email == email)).first()


def _mark_bounced(db: Session, enrollment: MailEnrollment, detail: str, message_id: str | None, now: datetime) -> bool:
    if enrollment.status in (EnrollmentStatus.BOUNCED, EnrollmentStatus.UNSUBSCRIBED):
        return False
    enrollment.status = EnrollmentStatus.BOUNCED
    enrollment.next_action_at = None
    enrollment.updated_at = now
    engine._event(db, EventKind.BOUNCED, enrollment, detail=detail, message_id=message_id, now=now)
    return True


def _register_optout(email: str, route_id: int | None, said: str) -> None:
    with SessionLocal() as db, optout_session() as odb:
        register_exclusion(
            odb,
            db,
            email=email,
            source=OptoutSource.FUTURE_EMAIL_UNSUBSCRIBE,
            campaign_ref=f"ruta-{route_id}" if route_id else None,
            reason="Pidió la baja respondiendo el correo",
            notes=f"Respuesta: «{said}»"[:1000],
            capture_request=False,
            actor=Actor.system("lector de respuestas"),
        )


def handle(db: Session, sender: MailSender, raw: bytes, now: datetime) -> str:
    """Procesa un correo de la bandeja. Devuelve qué fue: bounced · replied · auto · ignored."""
    incoming = replies.parse(raw)
    own = {normalize_email(sender.from_email or ""), normalize_email(sender.smtp_username or "")}
    if incoming.from_email and incoming.from_email in own:
        return "ignored"  # copia de un correo propio
    if _already_seen(db, incoming.message_id):
        return "ignored"

    if incoming.bounce:
        targets: list[MailEnrollment] = []
        for address in incoming.failed_recipients:
            found = _enrollment_by_email(db, address)
            if found is not None:
                targets.append(found)
        if not targets and not incoming.failed_recipients:
            found = _enrollment_by_ids(db, incoming.original_ids)  # aviso sin informe estándar
            if found is not None:
                targets.append(found)
        changed = False
        for enrollment in targets:
            detail = "Rebote recibido en la bandeja: la dirección no existe o no acepta correo"
            changed = _mark_bounced(db, enrollment, detail, incoming.message_id, now) or changed
        if changed:
            owners = {e.sender_id for e in targets if e.sender_id}
            for owner_id in owners:
                owner = db.get(MailSender, owner_id)
                if owner is not None:
                    engine.check_bounce_rate(db, owner, now)
            db.commit()
            return "bounced"
        return "ignored"

    enrollment = _enrollment_by_ids(db, incoming.reply_to_ids) or _enrollment_by_email(db, incoming.from_email)
    if enrollment is None:
        return "ignored"  # no es de nadie a quien le hayamos escrito

    if incoming.automatic:
        engine._event(
            db, EventKind.AUTO_REPLY, enrollment,
            detail=f"Respuesta automática: «{replies.snippet(incoming.subject, 160)}». La ruta sigue.",
            message_id=incoming.message_id, now=now,
        )
        db.commit()
        return "auto"

    intent = replies.classify(incoming.text)
    said = replies.snippet(incoming.text) or "(sin texto)"
    who = "" if incoming.from_email == enrollment.email else f" desde {incoming.from_email}"
    engine._event(
        db, EventKind.REPLIED, enrollment,
        detail=f"Respondió{who} ({replies.INTENT_ES[intent]}): «{said}»",
        message_id=incoming.message_id, now=now,
    )
    if intent == "unsubscribe":
        enrollment.outcome = "not_interested"
        if enrollment.status != EnrollmentStatus.BOUNCED:
            enrollment.status = EnrollmentStatus.UNSUBSCRIBED
        enrollment.next_action_at = None
        enrollment.updated_at = now
        engine._event(db, EventKind.UNSUBSCRIBED, enrollment, detail="Pidió por correo que no le escriban más: queda en la lista de exclusión", now=now)
        db.commit()
        for email in {enrollment.email, incoming.from_email}:
            if email:
                try:
                    _register_optout(email, enrollment.route_id, said)
                except Exception:  # noqa: BLE001 - la ruta ya quedó detenida; se puede registrar a mano
                    log.exception("No se pudo registrar la baja pedida por correo de %s", email)
        log.warning("%s pidió la baja respondiendo el correo", enrollment.email)
        return "replied"

    if intent in ("interested", "not_interested") or enrollment.outcome is None:
        enrollment.outcome = intent
    enrollment.updated_at = now
    if enrollment.status in EnrollmentStatus.OPEN:
        engine._finish(db, enrollment, now, "Respondió por correo: no se le envía nada más de la ruta")
    db.commit()
    log.info("Respuesta de %s (%s)", enrollment.email, replies.INTENT_ES[intent])
    return "replied"


# --------------------------------------------------------------------------- #
# Revisión de los buzones
# --------------------------------------------------------------------------- #
def poll_sender(db: Session, sender: MailSender, now: datetime) -> dict:
    summary = {"read": 0, "replied": 0, "bounced": 0, "auto": 0, "ignored": 0}
    since = now - timedelta(days=settings.mail_imap_lookback_days)
    try:
        config = imap_config(sender)
        messages, validity = fetch_new(config, sender.imap_last_uid, sender.imap_uidvalidity, since)
    except InboxError as exc:
        sender.imap_error = str(exc)[:500]
        sender.imap_checked_at = now
        db.commit()
        log.warning("Bandeja de «%s»: %s", sender.name, exc)
        return summary
    if validity != sender.imap_uidvalidity:
        sender.imap_last_uid = None
    for uid, raw in messages:
        try:
            result = handle(db, sender, raw, now)
        except Exception:  # noqa: BLE001 - un correo raro no detiene la lectura
            db.rollback()
            log.exception("No se pudo procesar el correo %s de la bandeja de «%s»", uid, sender.name)
            result = "ignored"
        summary["read"] += 1
        summary[result] = summary.get(result, 0) + 1
        sender.imap_last_uid = max(int(sender.imap_last_uid or 0), uid)
    sender.imap_uidvalidity = validity
    sender.imap_checked_at = now
    sender.imap_error = None
    db.commit()
    return summary


def poll_all(now: datetime | None = None) -> dict:
    """Revisa todas las bandejas activas. Funciona aunque el envío esté apagado: las bajas y
    respuestas que lleguen deben respetarse igual."""
    now = now or engine.utcnow()
    total = {"senders": 0, "read": 0, "replied": 0, "bounced": 0, "auto": 0, "ignored": 0, "skipped_reason": None}
    if not _poll_lock.acquire(blocking=False):
        total["skipped_reason"] = "busy"
        return total
    conn = None
    try:
        if is_postgres():
            conn = db_engine.connect()
            if not conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": _PG_LOCK_KEY}).scalar():
                total["skipped_reason"] = "other-instance"
                return total
        with SessionLocal() as db:
            senders = db.scalars(select(MailSender).where(MailSender.imap_enabled.is_(True)).order_by(MailSender.id)).all()
            for sender in senders:
                result = poll_sender(db, sender, now)
                total["senders"] += 1
                for key, value in result.items():
                    total[key] = total.get(key, 0) + value
        state.last_error = None
        if total["replied"] or total["bounced"]:
            log.info("Bandejas revisadas: %d respuesta(s), %d rebote(s)", total["replied"], total["bounced"])
        return total
    except Exception as exc:  # noqa: BLE001 - el lector no debe tumbar el motor
        state.last_error = f"{exc.__class__.__name__}: {exc}"[:500]
        log.exception("Error revisando las bandejas")
        total["skipped_reason"] = "exception"
        return total
    finally:
        if conn is not None:
            try:
                conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": _PG_LOCK_KEY})
                conn.commit()
            finally:
                conn.close()
        state.last_poll_at = now
        state.last_summary = {k: v for k, v in total.items() if k != "skipped_reason"}
        _poll_lock.release()
