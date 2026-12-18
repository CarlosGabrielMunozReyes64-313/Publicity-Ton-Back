"""Qué hacer con cada mensaje que llega por WhatsApp o Telegram, y reglas para responder.

Al llegar un mensaje:
1. Se guarda y se busca el código «PZ-…» del correo (o el /start de Telegram). Si no hay código,
   se intenta por el teléfono, contra los contactos de la base.
2. Si se vincula a alguien de una ruta de correo: la ruta se detiene (ya contestó) y queda como
   interesado.
3. «BAJA», «STOP», «no me escriban»… → no se le escribe más (y si se conoce su correo, entra en la
   lista de exclusión con su teléfono). «SÍ» después de la bienvenida → aceptó más mensajes.
4. Al primer mensaje se contesta con la bienvenida (si está activada).

Para responder: dentro de las 24 h desde su último mensaje, libre. Fuera de ellas es un mensaje que
inicia la empresa: exige que haya aceptado, el horario de la Ley 2300 y, en WhatsApp, una
plantilla aprobada por Meta.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.chat import channels, codes
from app.chat.models import (
    LEGACY_WELCOMES,
    ChatChannel,
    ChatContact,
    ChatMessage,
    ChatSettings,
    default_welcome,
    default_welcome_en,
)
from app.config import settings
from app.constants import OptoutSource
from app.core.logbus import get_logger
from app.core.normalizer import normalize_phone
from app.core.optout import register_exclusion
from app.crm.audit import Actor
from app.database import SessionLocal, optout_session
from app.mail import engine, replies
from app.mail.models import EnrollmentStatus, EventKind, MailEnrollment, MailRoute
from app.models import Contact

log = get_logger("chat")

WINDOW = timedelta(hours=24)
CHANNEL_ES = {ChatChannel.WHATSAPP: "WhatsApp", ChatChannel.TELEGRAM: "Telegram"}
OPT_OUT_WORDS = {
    "baja", "stop", "/stop", "parar", "alto", "cancelar", "unsubscribe", "darme de baja", "no mas", "no mas mensajes",
    "stop messages", "remove me", "opt out", "optout",
}
OPT_IN_WORDS = {
    "si", "yes", "acepto", "claro", "dale", "ok", "si acepto", "si quiero", "si por favor",
    "yes please", "sure", "yep", "okay", "i agree",
}
OPT_OUT_REPLIES = {
    "es": "Listo, no te enviaremos más mensajes por aquí. Si cambias de opinión, escríbenos cuando quieras.",
    "en": "Done, we won't message you here anymore. If you change your mind, write to us anytime.",
}
OPT_OUT_REPLY = OPT_OUT_REPLIES["es"]
# Frases típicas de quien escribe en inglés (el mensaje ya escrito del enlace de WhatsApp en inglés incluido)
_ENGLISH_HINTS = re.compile(r"\b(hi|hello|hey|i'?d like|know more|good (morning|afternoon)|thanks|thank you|please)\b")


def opt_in_reply(language: str = "es") -> str:
    if language == "en":
        return (f"Great! We'll message you here with {settings.brand_name} updates. "
                "If at any point you'd rather not receive messages, reply STOP.")
    return (f"¡Perfecto! Te escribiremos por aquí con información de {settings.brand_name}. "
            "Si en algún momento no quieres más mensajes, responde BAJA.")


def contact_language(contact: ChatContact) -> str:
    return "en" if contact.language == "en" else "es"


def _guess_language(text: str, hint: str | None) -> str:
    """Telegram dice el idioma de la app; en WhatsApp se mira el texto. Ante la duda, español."""
    if hint:
        return "en" if hint.lower().startswith("en") else "es"
    lowered = (text or "").lower()
    if re.search(r"[áéíóúñ¿¡]", lowered) or re.search(r"\b(hola|quiero|gracias|buen[oa]s|informaci[oó]n)\b", lowered):
        return "es"
    return "en" if _ENGLISH_HINTS.search(lowered) else "es"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _plain(text: str) -> str:
    folded = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii").lower()
    folded = re.sub(r"[^\w\s/]", " ", folded)
    return re.sub(r"\s+", " ", folded).strip()


def get_settings_row(db: Session) -> ChatSettings:
    row = db.get(ChatSettings, 1)
    if row is None:
        row = ChatSettings(id=1)
        db.add(row)
        db.commit()
    else:
        changed = False
        if (row.welcome_text or "").strip() in LEGACY_WELCOMES:
            row.welcome_text = default_welcome()  # texto de fábrica con la marca anterior
            changed = True
        if row.welcome_text_en is None:
            row.welcome_text_en = default_welcome_en()  # fila creada antes de que existieran las rutas en inglés
            changed = True
        if changed:
            db.commit()
    return row


def welcome_for(config: ChatSettings, language: str) -> str:
    if language == "en":
        return (config.welcome_text_en or "").strip()
    return (config.welcome_text or "").strip()


# --------------------------------------------------------------------------- #
# Horario de la Ley 2300 (mensajes que inicia la empresa)
# --------------------------------------------------------------------------- #
def legal_hours(now: datetime) -> bool:
    """Lunes a viernes de 7:00 a 19:00 y sábados de 8:00 a 15:00 (hora de CHAT_TIMEZONE).
    Domingos no. Los festivos no se calculan: evita programar envíos esos días."""
    try:
        zone = ZoneInfo(settings.chat_timezone)
    except (ZoneInfoNotFoundError, ValueError):
        zone = ZoneInfo("America/Bogota")
    local = now.astimezone(zone)
    minutes = local.hour * 60 + local.minute
    if local.weekday() < 5:
        return 7 * 60 <= minutes < 19 * 60
    if local.weekday() == 5:
        return 8 * 60 <= minutes < 15 * 60
    return False


def window_open(contact: ChatContact, now: datetime) -> bool:
    last = _aware(contact.last_inbound_at)
    return bool(last and now - last < WINDOW)


# --------------------------------------------------------------------------- #
# Mensajes que llegan
# --------------------------------------------------------------------------- #
@dataclass
class Reply:
    contact_id: int
    text: str


def _find_enrollment_by_phone(db: Session, phone: str | None) -> MailEnrollment | None:
    if not phone:
        return None
    emails = db.scalars(select(Contact.email).where(Contact.phone == phone, Contact.email.is_not(None)).limit(5)).all()
    for email in emails:
        found = db.scalars(select(MailEnrollment).where(MailEnrollment.email == email)).first()
        if found is not None:
            return found
    return None


def _link(db: Session, contact: ChatContact, enrollment: MailEnrollment, how: str, code: str | None, now: datetime) -> None:
    route = db.get(MailRoute, enrollment.route_id)
    if route is not None and route.language in ("es", "en"):
        contact.language = route.language  # contesta en el idioma del correo que recibió
    contact.enrollment_id = enrollment.id
    contact.email = enrollment.email
    contact.ref_code = code
    contact.linked_by = how
    if enrollment.outcome in (None, "other"):
        enrollment.outcome = "interested"
    enrollment.updated_at = now
    where = CHANNEL_ES.get(contact.channel, contact.channel)
    who = contact.phone or (f"@{contact.username}" if contact.username else contact.external_id)
    engine._event(db, EventKind.CHAT, enrollment, detail=f"Escribió por {where} ({who}){' con el código del correo' if code else ''}", now=now)
    if enrollment.status in EnrollmentStatus.OPEN:
        engine._finish(db, enrollment, now, f"Escribió por {where}: no se le envían más correos de la ruta")


def _register_optout(contact: ChatContact) -> None:
    if not contact.email:
        return  # sin correo conocido no hay fila en la lista de exclusión: queda marcado en el chat
    with SessionLocal() as db, optout_session() as odb:
        register_exclusion(
            odb,
            db,
            email=contact.email,
            phone=contact.phone,
            source=OptoutSource.FUTURE_EMAIL_UNSUBSCRIBE,
            reason=f"Pidió la baja por {CHANNEL_ES.get(contact.channel, contact.channel)}",
            capture_request=False,
            actor=Actor.system(f"chat {contact.channel}"),
        )


def handle_inbound(db: Session, *, channel: str, external_id: str, text: str, message_id: str | None,
                   name: str | None = None, phone: str | None = None, username: str | None = None,
                   language_hint: str | None = None, now: datetime | None = None) -> list[Reply]:
    """Guarda el mensaje, vincula, aplica baja/aceptación y devuelve las respuestas automáticas."""
    now = now or utcnow()
    external_key = f"{channel}:{message_id}" if message_id else None
    if external_key and db.scalar(select(ChatMessage.id).where(ChatMessage.external_id == external_key).limit(1)):
        return []  # reintento del mismo mensaje

    contact = db.scalars(select(ChatContact).where(ChatContact.channel == channel, ChatContact.external_id == external_id)).first()
    is_new = contact is None
    if contact is None:
        contact = ChatContact(channel=channel, external_id=external_id, created_at=now, updated_at=now, unread=0)
        db.add(contact)
    if phone:
        contact.phone = normalize_phone(phone) or contact.phone
    if name:
        contact.name = name.strip()[:120] or contact.name
    if username:
        contact.username = username.strip()[:64] or contact.username
    previous_inbound = _aware(contact.last_inbound_at)
    contact.last_inbound_at = now
    contact.unread = (contact.unread or 0) + 1
    contact.updated_at = now
    db.flush()
    db.add(ChatMessage(chat_contact_id=contact.id, direction="in", text=(text or "")[:4000], external_id=external_key,
                       status="received", created_at=now))

    if contact.enrollment_id is None:
        found = codes.find_ref(text)
        if found and found[0] > 0:
            enrollment = db.get(MailEnrollment, found[0])
            if enrollment is not None:
                _link(db, contact, enrollment, "code", found[1], now)
        if contact.enrollment_id is None:
            enrollment = _find_enrollment_by_phone(db, contact.phone)
            if enrollment is not None:
                _link(db, contact, enrollment, "phone", None, now)
    if contact.language is None:
        contact.language = _guess_language(text, language_hint)
    language = contact_language(contact)

    replies_out: list[Reply] = []
    plain = _plain(text)
    wants_out = plain in OPT_OUT_WORDS or replies.classify(text) == "unsubscribe"
    if wants_out:
        if contact.opted_out_at is None:
            contact.opted_out_at = now
            contact.opted_in_at = None
            if contact.enrollment_id:
                enrollment = db.get(MailEnrollment, contact.enrollment_id)
                if enrollment is not None:
                    enrollment.outcome = "not_interested"
                    if enrollment.status != EnrollmentStatus.BOUNCED:
                        enrollment.status = EnrollmentStatus.UNSUBSCRIBED
                    enrollment.next_action_at = None
                    engine._event(db, EventKind.UNSUBSCRIBED, enrollment,
                                  detail=f"Pidió la baja por {CHANNEL_ES.get(channel, channel)}", now=now)
            replies_out.append(Reply(contact.id, OPT_OUT_REPLIES[language]))
        db.commit()
        try:
            _register_optout(contact)
        except Exception:  # noqa: BLE001 - el chat ya quedó marcado; se puede registrar a mano
            log.exception("No se pudo registrar la baja del chat %s", contact.id)
        return replies_out

    if contact.opted_out_at is not None and plain not in OPT_IN_WORDS:
        db.commit()
        return []  # pidió la baja: se guarda lo que escriba, sin respuestas automáticas

    if plain in OPT_IN_WORDS and previous_inbound is not None and contact.opted_in_at is None:
        contact.opted_in_at = now
        contact.opted_out_at = None
        replies_out.append(Reply(contact.id, opt_in_reply(language)))
    elif is_new or (previous_inbound and now - previous_inbound > timedelta(days=30)):
        config = get_settings_row(db)
        welcome = welcome_for(config, language)
        if config.auto_reply and welcome:
            replies_out.append(Reply(contact.id, welcome))
    db.commit()
    log.info("Mensaje de %s por %s%s", contact.phone or contact.username or contact.external_id,
             CHANNEL_ES.get(channel, channel), f" (vinculado a {contact.email})" if contact.email else "")
    return replies_out


# --------------------------------------------------------------------------- #
# Mensajes que salen
# --------------------------------------------------------------------------- #
class SendRefused(Exception):
    """No se puede enviar ese mensaje a esa persona ahora (con el motivo en español)."""


def check_send(contact: ChatContact, now: datetime, *, template: bool) -> None:
    if contact.opted_out_at is not None:
        raise SendRefused("Pidió no recibir más mensajes por este canal.")
    if window_open(contact, now) and not template:
        return  # respuesta dentro de las 24 h desde su último mensaje
    if contact.opted_in_at is None:
        raise SendRefused("Pasaron más de 24 h desde su último mensaje y no aceptó recibir más mensajes: espera a que vuelva a escribir.")
    if not legal_hours(now):
        raise SendRefused("Fuera del horario permitido (lunes a viernes 7:00–19:00, sábados 8:00–15:00, sin domingos ni festivos).")
    if contact.channel == ChatChannel.WHATSAPP and not template:
        raise SendRefused("WhatsApp solo deja escribir fuera de las 24 h con una plantilla aprobada por Meta.")


def send(db: Session, contact: ChatContact, *, text: str = "", template_name: str | None = None,
         template_language: str = "es", automatic: bool = False, now: datetime | None = None) -> ChatMessage:
    """Envía y guarda el mensaje. Las respuestas automáticas siempre van dentro de las 24 h."""
    now = now or utcnow()
    template = bool(template_name)
    if not automatic:
        check_send(contact, now, template=template)
    elif contact.opted_out_at is not None and text not in OPT_OUT_REPLIES.values():
        raise SendRefused("Pidió no recibir más mensajes por este canal.")
    shown = f"[Plantilla «{template_name}» ({template_language})]" if template else text
    message = ChatMessage(chat_contact_id=contact.id, direction="out", text=shown[:4000], status="sent",
                          automatic=automatic, created_at=now)
    try:
        if contact.channel == ChatChannel.WHATSAPP:
            if template:
                external = channels.transport["whatsapp_template"](contact.external_id, template_name, template_language)
            else:
                external = channels.transport["whatsapp_text"](contact.external_id, text)
        elif contact.channel == ChatChannel.TELEGRAM:
            if template:
                raise SendRefused("Las plantillas son solo de WhatsApp.")
            external = channels.transport["telegram_text"](contact.external_id, text)
        else:
            raise SendRefused("Canal desconocido.")
        message.external_id = f"{contact.channel}:{external}" if external else None
        contact.last_outbound_at = now
    except channels.ChatSendError as exc:
        message.status = "failed"
        message.error = str(exc)[:500]
        log.warning("No se pudo enviar por %s a %s: %s", contact.channel, contact.external_id, exc)
    db.add(message)
    db.commit()
    return message


def send_replies(pending: list[Reply]) -> None:
    """Envía las respuestas automáticas (en segundo plano, después de contestar al webhook)."""
    if not pending:
        return
    with SessionLocal() as db:
        for reply in pending:
            contact = db.get(ChatContact, reply.contact_id)
            if contact is None:
                continue
            try:
                send(db, contact, text=reply.text, automatic=True)
            except SendRefused:
                continue
