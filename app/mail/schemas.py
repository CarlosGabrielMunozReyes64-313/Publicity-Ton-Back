"""Esquemas de la API de rutas de envío."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.normalizer import normalize_email

Outcome = Literal["interested", "not_interested", "other"]
OUTCOMES = ("interested", "not_interested", "other")
_KEY_RE = re.compile(r"^[a-z0-9_-]{1,40}$")


def _email(value: str | None, *, required: bool) -> str | None:
    if value is None or not str(value).strip():
        if required:
            raise ValueError("Escribe un correo")
        return None
    normalized = normalize_email(value)
    if not normalized:
        raise ValueError("Correo no válido")
    return normalized


# --------------------------------------------------------------------------- #
# Buzones
# --------------------------------------------------------------------------- #
class SenderIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    from_email: str
    from_name: str = Field(default="", max_length=120)
    reply_to: str | None = None
    smtp_host: str = Field(min_length=1, max_length=255)
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_security: Literal["starttls", "ssl", "none"] = "starttls"
    smtp_username: str | None = Field(default=None, max_length=254)
    smtp_password: str | None = Field(default=None, max_length=400)  # vacío = no cambiar
    clear_password: bool = False
    daily_limit: int = Field(default=50, ge=0, le=5000)
    interval_seconds: int = Field(default=90, ge=5, le=86400)
    enabled: bool = True
    # Lector de la bandeja (IMAP, mismo usuario y contraseña del SMTP)
    imap_enabled: bool = True
    imap_host: str | None = Field(default=None, max_length=255)  # vacío = se deduce del SMTP
    imap_port: int = Field(default=993, ge=1, le=65535)
    imap_folder: str = Field(default="INBOX", max_length=120)

    @field_validator("from_email")
    @classmethod
    def _from(cls, value: str) -> str:
        return _email(value, required=True)  # type: ignore[return-value]

    @field_validator("reply_to")
    @classmethod
    def _reply(cls, value: str | None) -> str | None:
        return _email(value, required=False)

    @field_validator("smtp_host")
    @classmethod
    def _host(cls, value: str) -> str:
        value = value.strip()
        if not re.fullmatch(r"[A-Za-z0-9.\-\[\]:]+", value):
            raise ValueError("Servidor SMTP no válido")
        return value

    @field_validator("imap_host")
    @classmethod
    def _imap_host(cls, value: str | None) -> str | None:
        value = (value or "").strip()
        if not value:
            return None
        if not re.fullmatch(r"[A-Za-z0-9.\-\[\]:]+", value):
            raise ValueError("Servidor IMAP no válido")
        return value

    @field_validator("imap_folder")
    @classmethod
    def _imap_folder(cls, value: str) -> str:
        value = (value or "").strip() or "INBOX"
        if any(ch in value for ch in "\r\n\x00"):
            raise ValueError("Carpeta no válida")
        return value


class SenderOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    from_email: str
    from_name: str
    reply_to: str | None
    smtp_host: str
    smtp_port: int
    smtp_security: str
    smtp_username: str | None
    has_password: bool = False
    daily_limit: int
    interval_seconds: int
    enabled: bool
    last_sent_at: datetime | None
    consecutive_failures: int
    paused_until: datetime | None
    last_error: str | None
    sent_24h: int = 0
    created_at: datetime
    imap_enabled: bool = False
    imap_host: str | None = None
    imap_host_effective: str = ""  # el que se usa de verdad (escrito o deducido del SMTP)
    imap_port: int = 993
    imap_folder: str = "INBOX"
    imap_checked_at: datetime | None = None
    imap_error: str | None = None


class SenderTestIn(BaseModel):
    to: str

    @field_validator("to")
    @classmethod
    def _to(cls, value: str) -> str:
        return _email(value, required=True)  # type: ignore[return-value]


# --------------------------------------------------------------------------- #
# Rutas
# --------------------------------------------------------------------------- #
class ButtonIn(BaseModel):
    key: str
    label: str = Field(min_length=1, max_length=60)
    outcome: Outcome = "other"
    next: str | None = None  # clave del paso siguiente; None = termina la ruta
    thanks: str = Field(default="", max_length=600)
    # Enlace opcional (página o calendario propio): tras confirmar, lleva allí con ?ref=<código>&utm_*
    url: str | None = Field(default=None, max_length=500)

    @field_validator("url")
    @classmethod
    def _url(cls, value: str | None) -> str | None:
        value = (value or "").strip()
        if not value:
            return None
        if not re.fullmatch(r"https?://[A-Za-z0-9.\-]+(:\d+)?(/[^\s\"<>]*)?", value):
            raise ValueError("El enlace debe empezar por https:// y no llevar espacios")
        return value

    @field_validator("key")
    @classmethod
    def _key(cls, value: str) -> str:
        if not _KEY_RE.fullmatch(value):
            raise ValueError("Clave de botón no válida (minúsculas, números, - y _)")
        return value

    @field_validator("next")
    @classmethod
    def _next(cls, value: str | None) -> str | None:
        return value or None


class StepIn(BaseModel):
    key: str
    name: str = Field(default="", max_length=80)
    subject: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=20000)
    buttons: list[ButtonIn] = Field(default_factory=list, max_length=3)
    wait_days: float = Field(default=4, ge=0, le=90)
    no_action_next: str | None = None

    @field_validator("key")
    @classmethod
    def _key(cls, value: str) -> str:
        if not _KEY_RE.fullmatch(value):
            raise ValueError("Clave de paso no válida (minúsculas, números, - y _)")
        return value

    @field_validator("no_action_next")
    @classmethod
    def _no_action(cls, value: str | None) -> str | None:
        return value or None

    @model_validator(mode="after")
    def _unique_buttons(self) -> "StepIn":
        keys = [b.key for b in self.buttons]
        if len(keys) != len(set(keys)):
            raise ValueError(f"El paso «{self.name or self.key}» tiene botones repetidos")
        return self


class RouteIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    enabled: bool = False
    priority: int = Field(default=100, ge=0, le=100000)
    sector: str | None = Field(default=None, max_length=40)
    countries: list[str] = Field(default_factory=list, max_length=60)
    levels: list[str] = Field(default_factory=lambda: ["A", "B", "C", "SIN"])
    sender_ids: list[int] = Field(default_factory=list)
    timezone: str = "America/Bogota"
    start_hour: int = Field(default=8, ge=0, le=23)
    end_hour: int = Field(default=18, ge=0, le=24)
    weekdays_only: bool = True
    physical_address: str = Field(default="", max_length=300)
    chat_links: bool = True  # enlaces de WhatsApp/Telegram con el código del contacto (si están configurados)
    language: Literal["es", "en"] = "es"  # idioma de lo que añade el sistema: pie, páginas de los enlaces y chat
    steps: list[StepIn] = Field(default_factory=list, max_length=20)

    @field_validator("sector")
    @classmethod
    def _sector(cls, value: str | None) -> str | None:
        return value.strip() or None if value else None

    @field_validator("countries")
    @classmethod
    def _countries(cls, value: list[str]) -> list[str]:
        out: list[str] = []
        for code in value:
            code = code.strip()
            code = code.lower() if code.lower() == "unknown" else code.upper()
            if code and code not in out:
                out.append(code)
        return out

    @field_validator("levels")
    @classmethod
    def _levels(cls, value: list[str]) -> list[str]:
        allowed = ("A", "B", "C", "D", "SIN")
        out = [lv.upper() for lv in value if lv.upper() in allowed]
        return list(dict.fromkeys(out))

    @field_validator("timezone")
    @classmethod
    def _tz(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("Zona horaria no válida") from exc
        return value

    @model_validator(mode="after")
    def _graph(self) -> "RouteIn":
        keys = [s.key for s in self.steps]
        if len(keys) != len(set(keys)):
            raise ValueError("Hay pasos con la misma clave")
        known = set(keys)
        for step in self.steps:
            label = step.name or step.key
            if step.no_action_next and step.no_action_next not in known:
                raise ValueError(f"El paso «{label}» apunta a un paso que no existe ({step.no_action_next})")
            if step.no_action_next == step.key:
                raise ValueError(f"El paso «{label}» no puede repetirse a sí mismo si no responde")
            for button in step.buttons:
                if button.next and button.next not in known:
                    raise ValueError(f"El botón «{button.label}» apunta a un paso que no existe ({button.next})")
        # La cadena «si no responde» no puede volver atrás: enviaría correos para siempre
        follow = {s.key: s.no_action_next for s in self.steps}
        for start in keys:
            seen = {start}
            current = follow.get(start)
            while current:
                if current in seen:
                    raise ValueError("La cadena «si no responde» forma un bucle: se enviaría para siempre")
                seen.add(current)
                current = follow.get(current)
        if self.enabled:
            if not self.steps:
                raise ValueError("Para activar la ruta agrega al menos un paso")
            if not self.physical_address.strip():
                raise ValueError("Para activar la ruta escribe la dirección física del pie del correo")
            if not self.levels:
                raise ValueError("Elige al menos un nivel")
        return self


class RouteOut(RouteIn):
    model_config = ConfigDict(from_attributes=True)

    id: int
    created_at: datetime
    updated_at: datetime
    steps: list[dict]  # type: ignore[assignment]

    @model_validator(mode="after")
    def _graph(self) -> "RouteOut":  # la validación ya se hizo al guardar
        return self


class PreviewIn(BaseModel):
    step_key: str | None = None
    step: StepIn | None = None  # vista previa de un paso aún sin guardar
    physical_address: str | None = None
    chat_links: bool | None = None
    language: Literal["es", "en"] | None = None


class PreviewOut(BaseModel):
    subject: str
    html: str
    text: str
    sample_email: str


class RouteTestIn(PreviewIn):
    to: str
    sender_id: int | None = None

    @field_validator("to")
    @classmethod
    def _to(cls, value: str) -> str:
        return _email(value, required=True)  # type: ignore[return-value]


class EnabledIn(BaseModel):
    enabled: bool


class MarkIn(BaseModel):
    outcome: Outcome
