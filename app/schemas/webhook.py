from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

_EMAIL_KEYS = ("email", "correo", "mail", "e-mail", "email_address", "emailAddress")
_PHONE_KEYS = ("phone", "telefono", "teléfono", "tel", "phone_number", "phoneNumber", "celular", "mobile", "whatsapp")
_URL_KEYS = ("source_url", "url", "source", "sourceUrl", "page_url", "website")


def _pick(data: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in data and data[key] not in (None, ""):
            return data[key]
    return None


class IngestContact(BaseModel):
    model_config = ConfigDict(extra="ignore")

    email: str | list[str] | None = None
    phone: str | list[str] | None = None
    source_url: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _aliases(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        email = _pick(data, _EMAIL_KEYS)
        phone = _pick(data, _PHONE_KEYS)
        source = _pick(data, _URL_KEYS)
        if isinstance(phone, (int, float)) and not isinstance(phone, bool):
            phone = str(int(phone))
        if isinstance(phone, list):
            phone = [str(int(p)) if isinstance(p, (int, float)) else str(p) for p in phone]
        return {"email": email, "phone": phone, "source_url": str(source) if source is not None else None}


class IngestPayload(BaseModel):
    """Payload aceptado por POST /api/webhook/ingest.

    Formatos admitidos:
    - {"service_origin": "n8n", "contacts": [{"email": "...", "phone": "..."}]}
    - [{"email": "..."}]  (lista directa de contactos)
    - {"contacts": "[{...}]"}  (contactos como JSON en texto, típico de salidas de LLM)
    - {"emails": [...], "phones": [...]}
    - {"email": "...", "phone": "..."}  (un único contacto)
    """

    model_config = ConfigDict(extra="ignore")

    service_origin: str | None = Field(default=None, description="n8n, dify, make, zapier, coze, botpress, gemini o custom_agent")
    batch_id: str | None = Field(default=None, max_length=128)
    source_url: str | None = Field(default=None, max_length=2048)
    contacts: list[IngestContact] = Field(default_factory=list)
    dry_run: bool = Field(default=False, description="Valida y cuenta duplicados sin guardar")

    @model_validator(mode="before")
    @classmethod
    def _flexible(cls, data: Any) -> Any:
        if isinstance(data, list):
            return {"contacts": data}
        if not isinstance(data, dict):
            return data
        data = dict(data)
        contacts = data.get("contacts")
        if isinstance(contacts, str):
            try:
                parsed = json.loads(contacts)
            except json.JSONDecodeError:
                parsed = []
            if isinstance(parsed, dict):
                parsed = parsed.get("contacts", [])
            data["contacts"] = parsed if isinstance(parsed, list) else []
        elif isinstance(contacts, dict):
            inner = contacts.get("contacts")
            data["contacts"] = inner if isinstance(inner, list) else [contacts]
        elif contacts is None:
            built: list[dict[str, Any]] = []
            if "emails" in data or "phones" in data:
                built += [{"email": e} for e in (data.get("emails") or [])]
                built += [{"phone": p} for p in (data.get("phones") or [])]
            elif _pick(data, _EMAIL_KEYS) is not None or _pick(data, _PHONE_KEYS) is not None:
                built.append({k: v for k, v in data.items() if k not in {"service_origin", "batch_id", "dry_run"}})
            data["contacts"] = built
        if data.get("batch_id") is not None:
            data["batch_id"] = str(data["batch_id"])
        return data


class IngestResponse(BaseModel):
    status: Literal["ok"]
    service_origin: str
    batch_id: str
    received: int
    valid: int
    invalid: int
    saved: int
    ignored_duplicates: int
    suppressed: int = Field(
        default=0, description="Bloqueados por la lista de exclusión publicitaria (no se guardan)"
    )
    suppressed_by_reason: dict[str, int] = Field(
        default_factory=dict, description="email · phone · company_domain (baja por NIT de la empresa)"
    )
    dry_run: bool


class WebhookInfo(BaseModel):
    method: Literal["POST"]
    endpoint_path: str
    url: str
    header_name: str
    api_key: str
    api_key_hint: str
    key_source: Literal["env", "file"]
    allowed_origins: list[str]
    max_contacts_per_ingest: int
    example_payload: dict[str, Any]
    example_response: dict[str, Any]


class RotateKeyResult(BaseModel):
    api_key: str
    api_key_hint: str
