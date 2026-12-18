"""API de chats: webhooks públicos de WhatsApp y Telegram (verificados) y rutas del panel (/api/chat)."""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, BackgroundTasks, Depends, Header, Query, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.chat import channels, codes, service
from app.chat.models import ChatChannel, ChatContact, ChatMessage
from app.config import settings
from app.core.errors import api_error
from app.core.logbus import get_logger
from app.database import get_db
from app.security import require_admin

log = get_logger("chat")

router = APIRouter(prefix="/api/chat", tags=["chats"], dependencies=[Depends(require_admin)])
public_router = APIRouter(prefix="/api/chat", tags=["chats (webhooks)"])


# --------------------------------------------------------------------------- #
# Esquemas
# --------------------------------------------------------------------------- #
class ChatSettingsIn(BaseModel):
    auto_reply: bool = True
    welcome_text: str = Field(default="", max_length=2000)
    welcome_text_en: str | None = Field(default=None, max_length=2000)  # None = no cambiarla


class ChatSendIn(BaseModel):
    text: str = Field(default="", max_length=4000)
    template_name: str | None = Field(default=None, max_length=120)
    template_language: str = Field(default="es", max_length=12)


class ChatContactOut(BaseModel):
    id: int
    channel: str
    external_id: str
    phone: str | None
    name: str | None
    username: str | None
    email: str | None
    enrollment_id: int | None
    linked_by: str | None
    language: str | None = None
    opted_in_at: datetime | None
    opted_out_at: datetime | None
    last_inbound_at: datetime | None
    last_outbound_at: datetime | None
    unread: int
    window_open: bool
    can_write: bool
    last_text: str | None = None
    created_at: datetime


class ChatMessageOut(BaseModel):
    id: int
    direction: str
    text: str
    status: str
    error: str | None
    automatic: bool
    created_at: datetime


def _contact_out(contact: ChatContact, now: datetime, last_text: str | None = None) -> ChatContactOut:
    try:
        service.check_send(contact, now, template=contact.channel == ChatChannel.WHATSAPP and not service.window_open(contact, now))
        can_write = True
    except service.SendRefused:
        can_write = False
    return ChatContactOut(
        id=contact.id, channel=contact.channel, external_id=contact.external_id, phone=contact.phone, name=contact.name,
        username=contact.username, email=contact.email, enrollment_id=contact.enrollment_id, linked_by=contact.linked_by,
        language=contact.language, opted_in_at=contact.opted_in_at, opted_out_at=contact.opted_out_at, last_inbound_at=contact.last_inbound_at,
        last_outbound_at=contact.last_outbound_at, unread=contact.unread or 0, window_open=service.window_open(contact, now),
        can_write=can_write, last_text=last_text, created_at=contact.created_at,
    )


def _webhook_url(path: str) -> str | None:
    return f"{settings.public_base_url}{path}" if settings.public_base_url else None


# --------------------------------------------------------------------------- #
# Panel
# --------------------------------------------------------------------------- #
@router.get("/status")
def chat_status(db: Session = Depends(get_db)) -> dict:
    config = service.get_settings_row(db)
    now = service.utcnow()
    counts = dict(db.execute(select(ChatContact.channel, func.count(ChatContact.id)).group_by(ChatContact.channel)).all())
    unread = int(db.scalar(select(func.coalesce(func.sum(ChatContact.unread), 0))) or 0)
    return {
        "whatsapp": {
            "number": settings.whatsapp_number or None,
            "links": bool(settings.whatsapp_number),
            "api": channels.whatsapp_ready(),
            "signature": bool(settings.whatsapp_app_secret),
            "verify_token": bool(settings.whatsapp_verify_token),
            "webhook_url": _webhook_url("/api/chat/whatsapp/webhook"),
            "sample_link": codes.whatsapp_link("PZ-EJEMPLO"),
            "sample_link_en": codes.whatsapp_link("PZ-EJEMPLO", "en"),
            "contacts": counts.get(ChatChannel.WHATSAPP, 0),
        },
        "telegram": {
            "username": settings.telegram_bot_username or None,
            "links": bool(settings.telegram_bot_username),
            "api": channels.telegram_ready(),
            "webhook_url": _webhook_url("/api/chat/telegram/webhook"),
            "sample_link": codes.telegram_link("PZ-EJEMPLO"),
            "contacts": counts.get(ChatChannel.TELEGRAM, 0),
        },
        "settings": {"auto_reply": config.auto_reply, "welcome_text": config.welcome_text,
                     "welcome_text_en": config.welcome_text_en or ""},
        "unread": unread,
        "legal_hours_now": service.legal_hours(now),
        "timezone": settings.chat_timezone,
    }


@router.put("/settings")
def update_settings(payload: ChatSettingsIn, db: Session = Depends(get_db)) -> dict:
    config = service.get_settings_row(db)
    config.auto_reply = payload.auto_reply
    config.welcome_text = payload.welcome_text.strip()
    if payload.welcome_text_en is not None:
        config.welcome_text_en = payload.welcome_text_en.strip()
    db.commit()
    return {"auto_reply": config.auto_reply, "welcome_text": config.welcome_text, "welcome_text_en": config.welcome_text_en or ""}


@router.get("/contacts")
def list_contacts(
    channel: str | None = Query(None),
    q: str | None = Query(None, max_length=120),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
) -> dict:
    query = select(ChatContact)
    if channel in ChatChannel.ALL:
        query = query.where(ChatContact.channel == channel)
    if q and q.strip():
        like = f"%{q.strip().lower()}%"
        query = query.where(or_(func.lower(ChatContact.name).like(like), func.lower(ChatContact.email).like(like),
                                ChatContact.phone.like(like), func.lower(ChatContact.username).like(like)))
    total = int(db.scalar(select(func.count()).select_from(query.subquery())) or 0)
    rows = db.scalars(query.order_by(ChatContact.last_inbound_at.desc().nullslast(), ChatContact.id.desc()).offset(offset).limit(limit)).all()
    now = service.utcnow()
    items = []
    for contact in rows:
        last = db.scalar(select(ChatMessage.text).where(ChatMessage.chat_contact_id == contact.id).order_by(ChatMessage.id.desc()).limit(1))
        items.append(_contact_out(contact, now, last))
    return {"items": items, "total": total}


def _get_contact(db: Session, contact_id: int) -> ChatContact:
    contact = db.get(ChatContact, contact_id)
    if contact is None:
        raise api_error(status.HTTP_404_NOT_FOUND, "NOT_FOUND", "Conversación no encontrada")
    return contact


@router.get("/contacts/{contact_id}/messages")
def contact_messages(contact_id: int, db: Session = Depends(get_db)) -> dict:
    contact = _get_contact(db, contact_id)
    messages = db.scalars(
        select(ChatMessage).where(ChatMessage.chat_contact_id == contact.id).order_by(ChatMessage.id.desc()).limit(300)
    ).all()
    if contact.unread:
        contact.unread = 0
        db.commit()
    return {
        "contact": _contact_out(contact, service.utcnow()),
        "messages": [ChatMessageOut.model_validate(m, from_attributes=True) for m in reversed(messages)],
    }


@router.post("/contacts/{contact_id}/send")
def send_message(contact_id: int, payload: ChatSendIn, db: Session = Depends(get_db)) -> dict:
    contact = _get_contact(db, contact_id)
    if not payload.template_name and not payload.text.strip():
        raise api_error(status.HTTP_400_BAD_REQUEST, "EMPTY", "Escribe el mensaje")
    try:
        message = service.send(db, contact, text=payload.text.strip(), template_name=(payload.template_name or "").strip() or None,
                               template_language=payload.template_language.strip() or "es")
    except service.SendRefused as exc:
        raise api_error(status.HTTP_409_CONFLICT, "NOT_ALLOWED", str(exc)) from exc
    if message.status == "failed":
        raise api_error(status.HTTP_502_BAD_GATEWAY, "CHANNEL_ERROR", message.error or "El canal rechazó el mensaje")
    return {"ok": True, "message": ChatMessageOut.model_validate(message, from_attributes=True)}


@router.post("/contacts/{contact_id}/optout")
def optout_contact(contact_id: int, db: Session = Depends(get_db)) -> dict:
    contact = _get_contact(db, contact_id)
    if contact.opted_out_at is None:
        contact.opted_out_at = service.utcnow()
        contact.opted_in_at = None
        db.commit()
        try:
            service._register_optout(contact)
        except Exception:  # noqa: BLE001
            log.exception("No se pudo registrar la baja del chat %s", contact.id)
    return {"ok": True}


@router.post("/telegram/connect")
def telegram_connect() -> dict:
    url = _webhook_url("/api/chat/telegram/webhook")
    if not url:
        raise api_error(status.HTTP_400_BAD_REQUEST, "NO_PUBLIC_URL", "Falta PUBLIC_BASE_URL")
    try:
        result = channels.telegram_connect(url)
    except channels.ChatSendError as exc:
        raise api_error(status.HTTP_502_BAD_GATEWAY, "TELEGRAM_ERROR", str(exc)) from exc
    if settings.telegram_bot_username and result.get("username") and result["username"].lower() != settings.telegram_bot_username.lower():
        result["warning"] = f"El bot se llama @{result['username']}: pon ese nombre en TELEGRAM_BOT_USERNAME"
    log.info("Webhook de Telegram conectado (@%s)", result.get("username"))
    return {"ok": True, **result}


# --------------------------------------------------------------------------- #
# Webhooks públicos
# --------------------------------------------------------------------------- #
@public_router.get("/whatsapp/webhook", include_in_schema=False)
def whatsapp_verify(
    mode: str | None = Query(None, alias="hub.mode"),
    token: str | None = Query(None, alias="hub.verify_token"),
    challenge: str | None = Query(None, alias="hub.challenge"),
) -> Response:
    """Verificación de Meta al registrar el webhook."""
    if mode == "subscribe" and settings.whatsapp_verify_token and token == settings.whatsapp_verify_token and challenge:
        return Response(content=challenge, media_type="text/plain")
    return Response(status_code=status.HTTP_403_FORBIDDEN)


def _whatsapp_messages(payload: dict) -> list[dict]:
    found = []
    for entry in payload.get("entry") or []:
        for change in entry.get("changes") or []:
            if change.get("field") != "messages":
                continue  # p. ej. smb_message_echoes (lo que se escribe desde la app)
            value = change.get("value") or {}
            names = {c.get("wa_id"): (c.get("profile") or {}).get("name") for c in value.get("contacts") or []}
            for message in value.get("messages") or []:
                kind = message.get("type")
                if kind == "text":
                    text = (message.get("text") or {}).get("body") or ""
                elif kind == "button":
                    text = (message.get("button") or {}).get("text") or ""
                elif kind == "interactive":
                    inter = message.get("interactive") or {}
                    text = ((inter.get("button_reply") or inter.get("list_reply") or {}).get("title")) or ""
                else:
                    text = f"[{kind or 'mensaje'}]"
                sender = str(message.get("from") or "")
                if sender:
                    found.append({"external_id": sender, "text": text, "message_id": message.get("id"), "name": names.get(sender)})
    return found


@public_router.post("/whatsapp/webhook", include_in_schema=False)
async def whatsapp_webhook(request: Request, background: BackgroundTasks,
                           x_hub_signature_256: str | None = Header(None), db: Session = Depends(get_db)) -> dict:
    if not settings.whatsapp_app_secret:
        raise api_error(status.HTTP_503_SERVICE_UNAVAILABLE, "NOT_CONFIGURED", "Falta WHATSAPP_APP_SECRET")
    body = await request.body()
    if not channels.whatsapp_signature_ok(body, x_hub_signature_256):
        raise api_error(status.HTTP_401_UNAUTHORIZED, "BAD_SIGNATURE", "Firma no válida")
    try:
        payload = await request.json()
    except ValueError:
        return {"ok": True}
    pending: list[service.Reply] = []
    for item in _whatsapp_messages(payload if isinstance(payload, dict) else {}):
        pending += service.handle_inbound(
            db, channel=ChatChannel.WHATSAPP, external_id=item["external_id"], text=item["text"],
            message_id=item["message_id"], name=item["name"], phone=f"+{item['external_id']}",
        )
    background.add_task(service.send_replies, pending)
    return {"ok": True}


@public_router.post("/telegram/webhook", include_in_schema=False)
async def telegram_webhook(request: Request, background: BackgroundTasks,
                           x_telegram_bot_api_secret_token: str | None = Header(None), db: Session = Depends(get_db)) -> dict:
    secret = channels.telegram_secret()
    if not secret or x_telegram_bot_api_secret_token != secret:
        raise api_error(status.HTTP_401_UNAUTHORIZED, "BAD_SECRET", "Secreto no válido")
    try:
        update = await request.json()
    except ValueError:
        return {"ok": True}
    message = (update or {}).get("message") or {}
    chat = message.get("chat") or {}
    if chat.get("type") != "private" or "id" not in chat:
        return {"ok": True}  # solo conversaciones privadas con el bot
    sender = message.get("from") or {}
    if sender.get("is_bot"):
        return {"ok": True}
    name = " ".join(x for x in (sender.get("first_name"), sender.get("last_name")) if x) or None
    text = message.get("text") or message.get("caption") or "[mensaje]"
    phone = (message.get("contact") or {}).get("phone_number")
    pending = service.handle_inbound(
        db, channel=ChatChannel.TELEGRAM, external_id=str(chat["id"]), text=text,
        message_id=f"{chat['id']}:{message.get('message_id')}", name=name, username=sender.get("username"), phone=phone,
        language_hint=sender.get("language_code"),
    )
    background.add_task(service.send_replies, pending)
    return {"ok": True}
