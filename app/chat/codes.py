"""Código de referencia de cada contacto de una ruta: «PZ-<id en base 36>-<firma>».

Va en el enlace de WhatsApp (mensaje ya escrito) y en el de Telegram (/start). Así, cuando alguien
escribe, se sabe de qué correo viene aunque lo haga desde otro número. La firma evita que un código
inventado se atribuya a otro contacto.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
from urllib.parse import quote

from app.config import get_optout_token_secret, settings

_CODE_RE = re.compile(r"\bPZ-([0-9A-Z]{1,12})-([A-Z2-7]{4})\b", re.IGNORECASE)
_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def _base36(number: int) -> str:
    if number == 0:
        return "0"
    out = ""
    while number:
        number, rest = divmod(number, 36)
        out = _ALPHABET[rest] + out
    return out


def _signature(body: str) -> str:
    key = hashlib.sha256(b"publicity-ton-chat-ref:" + get_optout_token_secret()).digest()
    digest = hmac.new(key, body.encode(), hashlib.sha256).digest()
    return base64.b32encode(digest).decode()[:4]


def make_ref(enrollment_id: int) -> str:
    body = _base36(int(enrollment_id))
    return f"PZ-{body}-{_signature(body)}"


def find_ref(text: str | None) -> tuple[int, str] | None:
    """(enrollment_id, código) del primer código válido del texto. `0` = correo de prueba."""
    for match in _CODE_RE.finditer(text or ""):
        body, signature = match.group(1).upper(), match.group(2).upper()
        if hmac.compare_digest(signature, _signature(body)):
            return int(body, 36), f"PZ-{body}-{signature}"
    return None


def whatsapp_link(code: str | None = None, language: str = "es") -> str | None:
    if not settings.whatsapp_number:
        return None
    if language == "en":
        text = f"Hi {settings.brand_name}, I'd like to know more" + (f" (code {code})" if code else "")
    else:
        text = f"Hola {settings.brand_name}, quiero saber más" + (f" (código {code})" if code else "")
    return f"https://wa.me/{settings.whatsapp_number}?text={quote(text)}"


def telegram_link(code: str | None = None) -> str | None:
    if not settings.telegram_bot_username:
        return None
    return f"https://t.me/{settings.telegram_bot_username}" + (f"?start={code}" if code else "")


def chat_links(enrollment_id: int, language: str = "es") -> list[tuple[str, str]]:
    """[(«WhatsApp», url), («Telegram», url)] con lo que esté configurado."""
    code = make_ref(enrollment_id)
    links = [("WhatsApp", whatsapp_link(code, language)), ("Telegram", telegram_link(code))]
    return [(label, url) for label, url in links if url]
