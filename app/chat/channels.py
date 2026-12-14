"""Envío por la API oficial de WhatsApp (Cloud API) y por la API de bots de Telegram."""

from __future__ import annotations

import hashlib
import hmac

import httpx

from app.config import settings


class ChatSendError(Exception):
    """El canal rechazó el mensaje o no está configurado."""


def whatsapp_ready() -> bool:
    return bool(settings.whatsapp_token and settings.whatsapp_phone_number_id)


def telegram_ready() -> bool:
    return bool(settings.telegram_bot_token)


def telegram_secret() -> str:
    """Secreto que Telegram manda en cada webhook (X-Telegram-Bot-Api-Secret-Token)."""
    if settings.telegram_webhook_secret:
        return settings.telegram_webhook_secret
    if not settings.telegram_bot_token:
        return ""
    return hashlib.sha256(b"publicity-ton-telegram:" + settings.telegram_bot_token.encode()).hexdigest()[:48]


def whatsapp_signature_ok(body: bytes, header: str | None) -> bool:
    """X-Hub-Signature-256 = «sha256=<hmac del cuerpo con el App Secret>»."""
    if not settings.whatsapp_app_secret or not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(settings.whatsapp_app_secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(header.removeprefix("sha256="), expected)


def _error_detail(response: httpx.Response) -> str:
    try:
        data = response.json()
    except ValueError:
        return f"HTTP {response.status_code}: {response.text[:300]}"
    error = data.get("error") if isinstance(data, dict) else None
    if isinstance(error, dict):
        return f"HTTP {response.status_code}: {error.get('message') or error}"[:480]
    if isinstance(data, dict) and data.get("description"):
        return f"HTTP {response.status_code}: {data['description']}"[:480]
    return f"HTTP {response.status_code}: {str(data)[:300]}"


def _whatsapp_post(payload: dict) -> str:
    if not whatsapp_ready():
        raise ChatSendError("Falta conectar la API de WhatsApp (WHATSAPP_TOKEN y WHATSAPP_PHONE_NUMBER_ID)")
    url = f"https://graph.facebook.com/{settings.whatsapp_api_version}/{settings.whatsapp_phone_number_id}/messages"
    try:
        response = httpx.post(url, json={"messaging_product": "whatsapp", **payload},
                              headers={"Authorization": f"Bearer {settings.whatsapp_token}"}, timeout=15)
    except httpx.HTTPError as exc:
        raise ChatSendError(f"No se pudo conectar con WhatsApp: {exc}") from exc
    if response.status_code >= 300:
        raise ChatSendError(_error_detail(response))
    messages = (response.json() or {}).get("messages") or [{}]
    return str(messages[0].get("id") or "")


def send_whatsapp_text(to: str, text: str) -> str:
    return _whatsapp_post({"to": to, "type": "text", "text": {"body": text[:4096], "preview_url": True}})


def send_whatsapp_template(to: str, name: str, language: str) -> str:
    return _whatsapp_post({"to": to, "type": "template", "template": {"name": name, "language": {"code": language}}})


def _telegram_call(method: str, payload: dict) -> dict:
    if not telegram_ready():
        raise ChatSendError("Falta TELEGRAM_BOT_TOKEN (el bot se crea con @BotFather)")
    url = f"https://api.telegram.org/bot{settings.telegram_bot_token}/{method}"
    try:
        response = httpx.post(url, json=payload, timeout=15)
    except httpx.HTTPError as exc:
        raise ChatSendError(f"No se pudo conectar con Telegram: {exc.__class__.__name__}") from exc
    data = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
    if response.status_code >= 300 or not data.get("ok"):
        raise ChatSendError(_error_detail(response))
    return data.get("result") or {}


def send_telegram_text(chat_id: str, text: str) -> str:
    result = _telegram_call("sendMessage", {"chat_id": chat_id, "text": text[:4096], "disable_web_page_preview": True})
    return str(result.get("message_id") or "")


def telegram_connect(webhook_url: str) -> dict:
    """Registra el webhook del bot y devuelve su nombre de usuario."""
    me = _telegram_call("getMe", {})
    _telegram_call(
        "setWebhook",
        {"url": webhook_url, "secret_token": telegram_secret(), "allowed_updates": ["message"], "drop_pending_updates": False},
    )
    return {"username": me.get("username"), "webhook_url": webhook_url}


# Se pueden sustituir en las pruebas
transport = {
    "whatsapp_text": send_whatsapp_text,
    "whatsapp_template": send_whatsapp_template,
    "telegram_text": send_telegram_text,
}
