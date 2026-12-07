"""Validadores compartidos por los esquemas de usuarios, contactos empresariales y exclusiones."""

from __future__ import annotations

import re
from typing import Annotated
from urllib.parse import urlparse

from pydantic import AfterValidator, BaseModel, BeforeValidator

from app.core.normalizer import normalize_email, normalize_phone


def _strip_or_none(value: object) -> object:
    if isinstance(value, str):
        value = value.strip()
        return value or None
    return value


def _email(value: str) -> str:
    normalized = normalize_email(value)
    if normalized is None:
        raise ValueError("Correo electrónico inválido")
    return normalized


def _phone(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = normalize_phone(value)
    if normalized is None:
        raise ValueError("Teléfono inválido: usa entre 7 y 15 dígitos (ej. +57 300 123 4567)")
    return normalized


def _website(value: str | None) -> str | None:
    if value is None:
        return None
    candidate = value if re.match(r"^https?://", value, re.IGNORECASE) else f"https://{value}"
    parsed = urlparse(candidate)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname or "." not in parsed.hostname:
        raise ValueError("Sitio web inválido (ej. https://empresa.com.co)")
    return candidate[:2048]


def _country(value: str | None) -> str | None:
    if value is None:
        return None
    code = value.strip().upper()
    if not re.fullmatch(r"[A-Z]{2}", code):
        raise ValueError("Usa el código ISO de 2 letras del país (CO, MX, US, ES...)")
    return code


def _tags(value: object) -> list[str] | None:
    """Etiquetas del CRM: minúsculas, sin espacios a los lados, sin repetir, ordenadas (máx. 50)."""
    if value is None:
        return None
    if isinstance(value, str):
        value = [part for part in re.split(r"[,;]", value)]
    if not isinstance(value, (list, tuple, set)):
        raise ValueError("tags debe ser una lista de textos")
    cleaned = sorted({str(item).strip().lower() for item in value if str(item).strip()})
    if len(cleaned) > 50:
        raise ValueError("Máximo 50 etiquetas")
    if any(len(tag) > 60 for tag in cleaned):
        raise ValueError("Cada etiqueta puede tener máximo 60 caracteres")
    return cleaned


# Texto opcional: '' o espacios → None
OptionalText = Annotated[str | None, BeforeValidator(_strip_or_none)]
# Correo obligatorio, normalizado en minúsculas
Email = Annotated[str, BeforeValidator(lambda v: v.strip() if isinstance(v, str) else v), AfterValidator(_email)]
OptionalEmail = Annotated[str | None, BeforeValidator(_strip_or_none), AfterValidator(lambda v: None if v is None else _email(v))]
Phone = Annotated[str | None, BeforeValidator(_strip_or_none), AfterValidator(_phone)]
Website = Annotated[str | None, BeforeValidator(_strip_or_none), AfterValidator(_website)]
CountryCode = Annotated[str | None, BeforeValidator(_strip_or_none), AfterValidator(_country)]
Tags = Annotated[list[str] | None, BeforeValidator(_tags)]


class Message(BaseModel):
    message: str
