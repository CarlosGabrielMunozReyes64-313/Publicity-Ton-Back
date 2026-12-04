"""Normalización y validación de correos, teléfonos y URLs."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable
from urllib.parse import unquote, urlparse

_EMAIL_RE = re.compile(
    r"^[a-z0-9.!#$%&'*+/=?^_`{|}~\-]{1,64}"
    r"@(?:[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?\.)+"
    r"(?:[a-z]{2,24}|xn--[a-z0-9\-]{2,59})$"
)

# "TLDs" que en realidad son extensiones de archivo (ej. logo@2x.png)
_FILE_EXTENSIONS = {
    "png", "jpg", "jpeg", "gif", "svg", "webp", "bmp", "ico", "tif", "tiff", "avif", "heic",
    "css", "js", "mjs", "map", "json", "xml", "mp4", "webm", "mp3", "wav", "woff", "woff2", "ttf", "eot",
}

# Dominios de ejemplo o técnicos que nunca son contactos reales
_BLOCKED_DOMAINS = {
    "example.com", "example.org", "example.net", "example.co", "domain.com", "yourdomain.com",
    "tudominio.com", "sudominio.com", "dominio.com", "midominio.com", "email.example",
    "sentry.io", "wixpress.com", "sentry.wixpress.com", "sentry-next.wixpress.com",
}
_BLOCKED_DOMAIN_SUFFIXES = (".sentry.io", ".wixpress.com", ".example.com", ".invalid", ".test", ".localhost")
_HEX_LOCAL_RE = re.compile(r"^[a-f0-9]{24,}$")


def normalize_email(value: Any) -> str | None:
    """Devuelve el correo en minúsculas y limpio, o None si no es válido."""
    if value is None:
        return None
    if not isinstance(value, str):
        value = str(value)
    email = unquote(value).strip()
    if not email:
        return None
    if email.lower().startswith("mailto:"):
        email = email[7:]
    email = email.split("?", 1)[0]
    email = email.strip().strip("<>()[]{}\"'`.,;:|").lower()
    if not email or " " in email or email.count("@") != 1:
        return None
    if len(email) > 254 or not _EMAIL_RE.match(email):
        return None
    local, domain = email.split("@", 1)
    if ".." in local or local.startswith(".") or local.endswith("."):
        return None
    tld = domain.rsplit(".", 1)[-1]
    if tld in _FILE_EXTENSIONS:
        return None
    if domain in _BLOCKED_DOMAINS or domain.endswith(_BLOCKED_DOMAIN_SUFFIXES):
        return None
    if _HEX_LOCAL_RE.match(local):
        return None
    return email


_EXTENSION_RE = re.compile(r"(?:;ext=|\bext\.?|\bextensi[oó]n\b|\bx\b|#)\s*\d+\s*$", re.IGNORECASE)
_PHONE_PREFIX_RE = re.compile(r"^(?:tel|callto|sms|whatsapp)\s*:\s*", re.IGNORECASE)


def normalize_phone(value: Any) -> str | None:
    """Devuelve el teléfono en formato limpio (`+` opcional seguido de 7-15 dígitos)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        value = str(int(value))
    if not isinstance(value, str):
        value = str(value)
    phone = unquote(value).strip()
    if not phone:
        return None
    phone = _PHONE_PREFIX_RE.sub("", phone)
    phone = _EXTENSION_RE.sub("", phone).strip()
    has_plus = phone.startswith("+")
    digits = re.sub(r"\D", "", phone)
    if not has_plus and digits.startswith("00") and len(digits) >= 11:
        digits = digits[2:]
        has_plus = True
    if len(digits) < 7 or len(digits) > 15:
        return None
    if len(set(digits)) == 1:
        return None
    if digits in {"1234567", "12345678", "123456789", "1234567890", "0123456789"}:
        return None
    return ("+" if has_plus else "") + digits


def phone_digits(value: str | None) -> str:
    return re.sub(r"\D", "", value or "")


def normalize_source_url(value: Any) -> str | None:
    if value is None:
        return None
    url = str(value).strip()
    if not url:
        return None
    return url[:2048]


def normalize_target_url(value: str) -> str | None:
    """Normaliza una URL a procesar por el scraper (añade https:// si falta)."""
    url = (value or "").strip().strip("\"'<>")
    if not url or url.startswith("#"):
        return None
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://", url):
        url = "https://" + url.lstrip("/")
    try:
        parsed = urlparse(url)
        host = parsed.hostname
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not host:
        return None
    if "." not in host and ":" not in host and host != "localhost":
        return None
    if len(url) > 2048:
        return None
    # Normaliza el host a minúsculas y elimina el fragmento
    netloc = parsed.netloc.lower()
    rebuilt = parsed._replace(netloc=netloc, fragment="").geturl()
    return rebuilt


def split_url_text(raw: str | Iterable[str]) -> list[str]:
    """Convierte texto libre (líneas, comas, espacios) o lista en URLs únicas normalizadas."""
    if isinstance(raw, str):
        parts = re.split(r"[\s,;]+", raw)
    else:
        parts = []
        for item in raw:
            parts.extend(re.split(r"[\s,;]+", str(item)))
    seen: set[str] = set()
    result: list[str] = []
    for part in parts:
        url = normalize_target_url(part)
        if url and url not in seen:
            seen.add(url)
            result.append(url)
    return result


@dataclass(frozen=True)
class NormalizedContact:
    email: str | None
    phone: str | None
    source_url: str | None = None

    @property
    def key(self) -> tuple[str, str]:
        return (self.email or "", self.phone or "")


def _first(value: Any) -> Any:
    if isinstance(value, (list, tuple)):
        return value[0] if value else None
    return value


def normalize_contact(email: Any, phone: Any, source_url: Any = None) -> NormalizedContact | None:
    """Normaliza un par email/teléfono. Devuelve None si ambos son inválidos."""
    e = normalize_email(_first(email))
    p = normalize_phone(_first(phone))
    if not e and not p:
        return None
    return NormalizedContact(email=e, phone=p, source_url=normalize_source_url(source_url))


def normalize_contact_dicts(items: Iterable[Any], default_source_url: str | None = None) -> tuple[list[NormalizedContact], int]:
    """Normaliza una lista heterogénea de contactos (dicts) y cuenta los inválidos.

    Acepta valores de email/teléfono como string o lista (se expanden en varios contactos).
    """
    valid: list[NormalizedContact] = []
    invalid = 0
    for item in items or []:
        if not isinstance(item, dict):
            invalid += 1
            continue
        emails = item.get("email")
        phones = item.get("phone")
        source = item.get("source_url") or default_source_url
        email_list = emails if isinstance(emails, (list, tuple)) else [emails]
        phone_list = phones if isinstance(phones, (list, tuple)) else [phones]
        if len(email_list) <= 1 and len(phone_list) <= 1:
            contact = normalize_contact(_first(email_list), _first(phone_list), source)
            if contact:
                valid.append(contact)
            else:
                invalid += 1
            continue
        produced = False
        for e in email_list:
            contact = normalize_contact(e, None, source)
            if contact:
                valid.append(contact)
                produced = True
        for p in phone_list:
            contact = normalize_contact(None, p, source)
            if contact:
                valid.append(contact)
                produced = True
        if not produced:
            invalid += 1
    return valid, invalid
