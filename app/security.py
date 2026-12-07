"""Dependencias de autenticación.

- Webhook: cabecera `X-API-Key` (obligatoria).
- Panel/API de administración (scraper, servicios, terminal): opcional. Si se define
  `ADMIN_API_KEY`, esas rutas exigen `X-Admin-Key` o `Authorization: Bearer <clave>`; también
  aceptan el token de sesión de un usuario aprobado con rol admin u operator.
  La lista de servicios (agentes IA) también la puede leer un usuario aprobado con rol viewer.
  El stream SSE de la terminal (EventSource no admite cabeceras) acepta también `?admin_key=`.
- Usuarios registrados (rutas /api/auth, /api/users, /api/company-contacts, /api/optout):
  `Authorization: Bearer <token de /api/auth/login>`. Solo pasan las cuentas con
  `is_approved = True` e `is_active = True`; el rol decide qué pueden hacer.
"""

from __future__ import annotations

import hmac
from dataclasses import dataclass

from fastapi import Depends, Header, HTTPException, Query, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.config import get_webhook_api_keys, settings
from app.constants import UserRole
from app.core.errors import api_error
from app.core.logbus import get_logger
from app.core.tokens import TokenError, decode_access_token, looks_like_jwt
from app.database import SessionLocal, get_db
from app.models import AppUser

_webhook_log = get_logger("webhook")
_auth_log = get_logger("auth")

_bearer = HTTPBearer(
    auto_error=False,
    scheme_name="Sesión de usuario",
    description="Token devuelto por POST /api/auth/login",
)
_CHALLENGE = {"WWW-Authenticate": "Bearer"}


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


def _panel_access(
    x_admin_key: str | None,
    authorization: str | None,
    admin_key: str | None,
    roles: frozenset[UserRole],
    forbidden_message: str,
) -> None:
    if not settings.admin_api_key:
        return
    token = x_admin_key
    if not token and authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    if not token and admin_key:
        token = admin_key.strip()
    if _matches(token, [settings.admin_api_key]):
        return
    if token and looks_like_jwt(token):
        # Usuario registrado: debe estar aprobado, activo y tener uno de los roles permitidos
        with SessionLocal() as db:
            user = resolve_user(db, token)
        if user.role in roles:
            return
        raise api_error(status.HTTP_403_FORBIDDEN, "FORBIDDEN_ROLE", forbidden_message)
    raise HTTPException(
        status.HTTP_401_UNAUTHORIZED,
        detail="Clave de administración requerida (X-Admin-Key)",
        headers=_CHALLENGE,
    )


_PANEL_EDITORS = frozenset({UserRole.ADMIN, UserRole.OPERATOR})
_PANEL_READERS = frozenset({UserRole.ADMIN, UserRole.OPERATOR, UserRole.VIEWER})


def require_admin(
    x_admin_key: str | None = Header(default=None, alias="X-Admin-Key"),
    authorization: str | None = Header(default=None),
    admin_key: str | None = Query(default=None, include_in_schema=False),
) -> None:
    """Panel completo: clave de administración o usuario aprobado con rol admin u operator."""
    _panel_access(x_admin_key, authorization, admin_key, _PANEL_EDITORS, "Tu rol no permite usar el panel de scraping")


def require_panel_reader(
    x_admin_key: str | None = Header(default=None, alias="X-Admin-Key"),
    authorization: str | None = Header(default=None),
) -> None:
    """Solo lectura (lista de servicios y agentes IA): cualquier usuario aprobado y activo, también viewer."""
    _panel_access(x_admin_key, authorization, None, _PANEL_READERS, "Tu cuenta no tiene acceso al panel")


def mask_secret(value: str | None) -> str | None:
    if not value:
        return None
    if len(value) <= 8:
        return "•" * len(value)
    return f"{value[:4]}••••••{value[-4:]}"


# --------------------------------------------------------------------------- #
# Usuarios registrados (token Bearer)
# --------------------------------------------------------------------------- #
def resolve_user(db: Session, token: str) -> AppUser:
    """Valida el token y relee el usuario: así una revocación tiene efecto inmediato."""
    try:
        claims = decode_access_token(token)
    except TokenError as exc:
        raise api_error(status.HTTP_401_UNAUTHORIZED, "INVALID_TOKEN", str(exc), headers=_CHALLENGE) from exc
    user = db.get(AppUser, claims.user_id)
    if user is None:
        raise api_error(status.HTTP_401_UNAUTHORIZED, "SESSION_REVOKED", "La cuenta ya no existe", headers=_CHALLENGE)
    if not user.is_approved:
        raise api_error(
            status.HTTP_403_FORBIDDEN, "PENDING_APPROVAL", "Tu cuenta está pendiente de aprobación por un administrador"
        )
    if not user.is_active:
        raise api_error(status.HTTP_403_FORBIDDEN, "ACCOUNT_DISABLED", "Tu acceso fue suspendido por un administrador")
    if user.token_version != claims.token_version:
        # Contraseña cambiada/restablecida o rol modificado después de emitir el token
        raise api_error(
            status.HTTP_401_UNAUTHORIZED,
            "SESSION_REVOKED",
            "La sesión ya no es válida: inicia sesión de nuevo",
            headers=_CHALLENGE,
        )
    return user


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    db: Session = Depends(get_db),
) -> AppUser:
    if credentials is None or not credentials.credentials:
        raise api_error(
            status.HTTP_401_UNAUTHORIZED,
            "NOT_AUTHENTICATED",
            "Inicia sesión y envía Authorization: Bearer <token>",
            headers=_CHALLENGE,
        )
    return resolve_user(db, credentials.credentials)


def require_roles(*roles: UserRole):  # type: ignore[no-untyped-def]
    """Dependencia: usuario aprobado y activo con uno de los roles indicados."""
    allowed = frozenset(roles)

    def dependency(user: AppUser = Depends(get_current_user)) -> AppUser:
        if user.role not in allowed:
            raise api_error(
                status.HTTP_403_FORBIDDEN,
                "FORBIDDEN_ROLE",
                f"Tu rol ({user.role.value}) no permite esta acción",
            )
        return user

    return dependency


# Cualquier usuario aprobado (lectura)
require_viewer = require_roles(UserRole.ADMIN, UserRole.OPERATOR, UserRole.VIEWER)
# Crear y editar datos
require_operator = require_roles(UserRole.ADMIN, UserRole.OPERATOR)
# Gestión de usuarios, borrados e importaciones
require_approved_admin = require_roles(UserRole.ADMIN)


@dataclass(frozen=True)
class Principal:
    """Quién hace la petición: un usuario aprobado o un sistema externo con la X-API-Key."""

    user: AppUser | None
    via_webhook_key: bool = False


def require_user_or_webhook_key(
    request: Request,
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    db: Session = Depends(get_db),
) -> Principal:
    """Consultas de la lista de exclusión: panel (token) o automatizaciones (X-API-Key)."""
    if x_api_key:
        if _matches(x_api_key.strip(), get_webhook_api_keys()):
            return Principal(user=None, via_webhook_key=True)
        _webhook_log.warning("Consulta de exclusión rechazada: X-API-Key inválida (cliente %s)", _client(request))
        raise api_error(status.HTTP_401_UNAUTHORIZED, "INVALID_API_KEY", "X-API-Key inválida")
    if credentials is not None and credentials.credentials:
        return Principal(user=resolve_user(db, credentials.credentials))
    raise api_error(
        status.HTTP_401_UNAUTHORIZED,
        "NOT_AUTHENTICATED",
        "Envía Authorization: Bearer <token> o la cabecera X-API-Key",
        headers=_CHALLENGE,
    )


def client_ip(request: Request) -> str:
    return _client(request)
