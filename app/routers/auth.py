"""Autenticación de usuarios registrados.

Flujo:
1. La persona se registra (POST /api/auth/register) → queda `is_approved = false`.
2. Un admin la aprueba (POST /api/users/{id}/approve).
3. Inicia sesión (POST /api/auth/login) → recibe un token Bearer.
   Si la cuenta no está aprobada o fue desactivada, el login se bloquea (403).
"""

from __future__ import annotations

import hmac
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Header, Request, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.constants import UserRole
from app.core import accounts
from app.core.errors import api_error
from app.core.logbus import get_logger
from app.core.passwords import burn_verification, hash_password, needs_rehash, password_problems, verify_password
from app.core.ratelimit import SlidingWindowLimiter
from app.core.tokens import create_access_token
from app.crm import audit
from app.crm.audit import Actor, add_event
from app.database import get_db
from app.models import AppUser
from app.schemas.auth import BootstrapAdminIn, ChangePasswordIn, LoginIn, RegisterIn, RegisterOut, TokenOut
from app.schemas.user import UserOut
from app.security import client_ip, get_current_user

router = APIRouter(prefix="/api/auth", tags=["auth"])
log = get_logger("auth")

# Intentos fallidos por (IP, correo), por IP y por correo (aunque cambie la IP); registros por IP
_WINDOW = settings.login_window_minutes * 60
_login_by_account = SlidingWindowLimiter(settings.login_max_attempts, _WINDOW)
_login_by_ip = SlidingWindowLimiter(settings.login_max_attempts * 4, _WINDOW)
_login_by_email = SlidingWindowLimiter(settings.login_max_attempts * 2, _WINDOW)
_register_by_ip = SlidingWindowLimiter(5, 3600)


def reset_rate_limits() -> None:
    """Usado por las pruebas."""
    for limiter in (_login_by_account, _login_by_ip, _login_by_email, _register_by_ip):
        limiter.reset()


def _check_password_policy(password: str, email: str) -> None:
    problems = password_problems(password, email=email)
    if problems:
        raise api_error(422, "WEAK_PASSWORD", "La contraseña " + "; ".join(problems))


def _token_response(user: AppUser) -> TokenOut:
    token, ttl = create_access_token(user.id, user.token_version, user.role.value)
    return TokenOut(access_token=token, expires_in=ttl, user=UserOut.model_validate(user))


@router.post("/login", response_model=TokenOut, summary="Iniciar sesión (solo cuentas aprobadas y activas)")
def login(payload: LoginIn, request: Request, db: Session = Depends(get_db)) -> TokenOut:
    ip = client_ip(request)
    account_key = f"{ip}|{payload.email}"
    wait = max(
        _login_by_account.retry_after(account_key),
        _login_by_ip.retry_after(ip),
        _login_by_email.retry_after(payload.email),
    )
    if wait:
        log.warning("Login bloqueado temporalmente para %s desde %s", payload.email, ip)
        raise api_error(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "TOO_MANY_ATTEMPTS",
            f"Demasiados intentos. Espera {wait} s e inténtalo de nuevo.",
            headers={"Retry-After": str(wait)},
        )

    user = db.scalar(select(AppUser).where(AppUser.email == payload.email))
    if user is None:
        burn_verification(payload.password)  # mismo tiempo de respuesta que un usuario real
        valid = False
    else:
        valid = verify_password(user.password_hash, payload.password)
    if not valid or user is None:
        _login_by_account.hit(account_key)
        _login_by_ip.hit(ip)
        _login_by_email.hit(payload.email)
        log.warning("Login fallido para %s desde %s", payload.email, ip)
        audit.record_now(
            "auth.login_failed",
            actor=Actor("user", user.id if user else None, payload.email),
            entity_type="user",
            entity_id=user.id if user else None,
            summary=f"Contraseña incorrecta para {payload.email}" if user else f"Correo sin cuenta: {payload.email}",
        )
        raise api_error(status.HTTP_401_UNAUTHORIZED, "INVALID_CREDENTIALS", "Correo o contraseña incorrectos")

    # La contraseña es correcta: solo ahora se revela el estado de la cuenta
    if not user.is_approved:
        raise api_error(
            status.HTTP_403_FORBIDDEN,
            "PENDING_APPROVAL",
            "Tu cuenta está pendiente de aprobación por un administrador",
        )
    if not user.is_active:
        raise api_error(status.HTTP_403_FORBIDDEN, "ACCOUNT_DISABLED", "Tu acceso fue suspendido por un administrador")

    _login_by_account.reset(account_key)
    if needs_rehash(user.password_hash):
        user.password_hash = hash_password(payload.password)
    user.last_login_at = datetime.now(timezone.utc)
    add_event(db, "auth.login", actor=Actor.user(user), entity_type="user", entity_id=user.id, summary="Sesión iniciada")
    db.commit()
    db.refresh(user)
    log.info("Sesión iniciada: %s (%s)", user.email, user.role.value)
    return _token_response(user)


@router.post(
    "/register",
    response_model=RegisterOut,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Solicitar una cuenta (queda pendiente de aprobación)",
)
def register(payload: RegisterIn, request: Request, db: Session = Depends(get_db)) -> RegisterOut:
    if not settings.allow_self_registration:
        raise api_error(
            status.HTTP_403_FORBIDDEN,
            "REGISTRATION_CLOSED",
            "El registro está cerrado: pide a un administrador que cree tu cuenta",
        )
    ip = client_ip(request)
    wait = _register_by_ip.retry_after(ip)
    if wait:
        raise api_error(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "TOO_MANY_ATTEMPTS",
            f"Demasiadas solicitudes. Espera {wait} s.",
            headers={"Retry-After": str(wait)},
        )
    _check_password_policy(payload.password, payload.email)
    _register_by_ip.hit(ip)

    message = "Solicitud recibida. Podrás iniciar sesión cuando un administrador apruebe tu cuenta."
    if db.scalar(select(AppUser.id).where(AppUser.email == payload.email)) is not None:
        # Misma respuesta que un registro nuevo: no se revela qué correos tienen cuenta
        log.info("Registro repetido para un correo existente: %s", payload.email)
        return RegisterOut(message=message)

    user = AppUser(
        full_name=payload.full_name.strip(),
        email=payload.email,
        password_hash=hash_password(payload.password),
        role=UserRole.VIEWER,
        is_approved=False,
        is_active=True,
    )
    db.add(user)
    try:
        db.flush()
        add_event(
            db, "auth.access_requested", actor=Actor.user(user), entity_type="user", entity_id=user.id,
            summary=f"Solicitud de acceso pendiente: {user.email}",
        )
        db.commit()
    except IntegrityError:
        db.rollback()
        return RegisterOut(message=message)
    log.warning("Nueva solicitud de acceso pendiente: %s (%s)", user.email, user.full_name)
    return RegisterOut(message=message)


@router.get("/me", response_model=UserOut, summary="Usuario de la sesión actual")
def me(user: AppUser = Depends(get_current_user)) -> AppUser:
    return user


@router.post("/change-password", response_model=TokenOut, summary="Cambiar mi contraseña (cierra las demás sesiones)")
def change_password(
    payload: ChangePasswordIn,
    user: AppUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> TokenOut:
    if not verify_password(user.password_hash, payload.current_password):
        raise api_error(status.HTTP_400_BAD_REQUEST, "INVALID_CREDENTIALS", "La contraseña actual no es correcta")
    if payload.new_password == payload.current_password:
        raise api_error(422, "WEAK_PASSWORD", "La nueva contraseña debe ser distinta de la actual")
    _check_password_policy(payload.new_password, user.email)
    user.password_hash = hash_password(payload.new_password)
    user.token_version += 1  # invalida los tokens anteriores
    add_event(
        db, "auth.password_changed", actor=Actor.user(user), entity_type="user", entity_id=user.id,
        summary="Contraseña cambiada (sesiones anteriores cerradas)",
    )
    db.commit()
    db.refresh(user)
    log.info("Contraseña cambiada: %s", user.email)
    return _token_response(user)


@router.post(
    "/bootstrap-admin",
    response_model=TokenOut,
    status_code=status.HTTP_201_CREATED,
    summary="Crear el PRIMER administrador (requiere X-Admin-Key; solo si no existe ninguno)",
)
def bootstrap_admin(
    payload: BootstrapAdminIn,
    x_admin_key: str | None = Header(default=None, alias="X-Admin-Key"),
    db: Session = Depends(get_db),
) -> TokenOut:
    if not settings.admin_api_key:
        raise api_error(
            status.HTTP_403_FORBIDDEN,
            "BOOTSTRAP_DISABLED",
            "Define ADMIN_API_KEY en el servidor o usa `python -m app.cli create-admin`",
        )
    if not x_admin_key or not hmac.compare_digest(x_admin_key.strip().encode(), settings.admin_api_key.encode()):
        raise api_error(status.HTTP_401_UNAUTHORIZED, "INVALID_ADMIN_KEY", "X-Admin-Key inválida")
    if accounts.has_any_admin(db):
        raise api_error(
            status.HTTP_409_CONFLICT,
            "ADMIN_EXISTS",
            "Ya existe un administrador: inicia sesión con él para crear o aprobar usuarios",
        )
    _check_password_policy(payload.password, payload.email)
    user = accounts.create_admin(
        db, email=payload.email, full_name=payload.full_name.strip(), password=payload.password,
        audit_actor=Actor.admin_key(),
    )
    return _token_response(user)
