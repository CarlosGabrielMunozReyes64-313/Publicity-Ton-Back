"""Tokens firmados.

- Sesión de usuario: JWT HS256 (`Authorization: Bearer <token>`) con `sub` = id del usuario
  y `ver` = `app_users.token_version`. En cada petición se vuelve a leer el usuario de la base:
  si un admin lo desactiva, el token deja de servir al instante.
- Enlace de baja publicitaria: `<payload>.<firma>` (HMAC-SHA256), sin caducidad, para el
  futuro módulo de envío de correos (encabezado List-Unsubscribe / enlace en el pie).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import uuid
from dataclasses import dataclass

import jwt

from app.config import get_auth_secret, get_optout_token_secret, settings

ISSUER = "publicity-ton"
AUDIENCE = "publicity-ton-api"
ALGORITHM = "HS256"


class TokenError(Exception):
    pass


@dataclass(frozen=True)
class AccessClaims:
    user_id: uuid.UUID
    token_version: int
    expires_at: int


def create_access_token(user_id: uuid.UUID, token_version: int, role: str) -> tuple[str, int]:
    """Devuelve (token, segundos de validez)."""
    now = int(time.time())
    ttl = settings.auth_token_ttl_minutes * 60
    payload = {
        "sub": str(user_id),
        "ver": token_version,
        "role": role,
        "iat": now,
        "exp": now + ttl,
        "iss": ISSUER,
        "aud": AUDIENCE,
        "typ": "access",
    }
    return jwt.encode(payload, get_auth_secret(), algorithm=ALGORITHM), ttl


def decode_access_token(token: str) -> AccessClaims:
    try:
        payload = jwt.decode(
            token,
            get_auth_secret(),
            algorithms=[ALGORITHM],
            audience=AUDIENCE,
            issuer=ISSUER,
            options={"require": ["sub", "exp", "iat", "ver"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise TokenError("La sesión expiró: inicia sesión de nuevo") from exc
    except jwt.PyJWTError as exc:
        raise TokenError("Token inválido") from exc
    if payload.get("typ") != "access":
        raise TokenError("Token inválido")
    try:
        return AccessClaims(uuid.UUID(payload["sub"]), int(payload["ver"]), int(payload["exp"]))
    except (ValueError, TypeError) as exc:
        raise TokenError("Token inválido") from exc


def looks_like_jwt(value: str | None) -> bool:
    return bool(value) and value.count(".") == 2 and value.startswith("eyJ")


# --------------------------------------------------------------------------- #
# Enlaces de baja (futuros correos publicitarios)
# --------------------------------------------------------------------------- #
def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def create_unsubscribe_token(email: str, campaign_ref: str | None = None) -> str:
    body = _b64(json.dumps({"e": email, "c": campaign_ref, "t": int(time.time())}, separators=(",", ":")).encode())
    signature = _b64(hmac.new(get_optout_token_secret(), body.encode(), hashlib.sha256).digest())
    return f"{body}.{signature}"


def read_unsubscribe_token(token: str) -> tuple[str, str | None] | None:
    """Devuelve (correo, campaña) si la firma es válida; None en caso contrario."""
    try:
        body, signature = token.strip().split(".", 1)
        expected = _b64(hmac.new(get_optout_token_secret(), body.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(signature, expected):
            return None
        data = json.loads(_unb64(body))
        email = data.get("e")
        if not isinstance(email, str) or "@" not in email:
            return None
        campaign = data.get("c")
        return email, campaign if isinstance(campaign, str) else None
    except (ValueError, json.JSONDecodeError, UnicodeDecodeError):
        return None
