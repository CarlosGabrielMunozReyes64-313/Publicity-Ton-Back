"""Dependencias de autenticación.

- Webhook: cabecera `X-API-Key` (obligatoria).
- Panel/API de administración: opcional. Si se define `ADMIN_API_KEY`, todas las rutas /api
  (excepto health, meta y webhook/ingest) exigen `X-Admin-Key` o `Authorization: Bearer <clave>`.
  El stream SSE de la terminal (EventSource no admite cabeceras) acepta también `?admin_key=`.
"""

from __future__ import annotations

import hmac

from fastapi import Header, HTTPException, Query, Request, status

from app.config import get_webhook_api_keys, settings
from app.core.logbus import get_logger

_webhook_log = get_logger("webhook")


def _matches(candidate: str | None, valid: list[str]) -> bool:
    if not candidate:
        return False
    return any(hmac.compare_digest(candidate.encode(), key.encode()) for key in valid)


def _client(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "desconocido"


def require_webhook_key(
    request: Request,
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
) -> str:
    if not x_api_key:
        _webhook_log.warning("Webhook rechazado: falta la cabecera X-API-Key (cliente %s)", _client(request))
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Falta la cabecera X-API-Key")
    if not _matches(x_api_key.strip(), get_webhook_api_keys()):
        _webhook_log.warning("Webhook rechazado: X-API-Key inválida (cliente %s)", _client(request))
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="X-API-Key inválida")
    return x_api_key


def require_admin(
    x_admin_key: str | None = Header(default=None, alias="X-Admin-Key"),
    authorization: str | None = Header(default=None),
    admin_key: str | None = Query(default=None, include_in_schema=False),
) -> None:
    if not settings.admin_api_key:
        return
    token = x_admin_key
    if not token and authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    if not token and admin_key:
        token = admin_key.strip()
    if not _matches(token, [settings.admin_api_key]):
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            detail="Clave de administración requerida (X-Admin-Key)",
            headers={"WWW-Authenticate": "Bearer"},
        )


def mask_secret(value: str | None) -> str | None:
    if not value:
        return None
    if len(value) <= 8:
        return "•" * len(value)
    return f"{value[:4]}••••••{value[-4:]}"
