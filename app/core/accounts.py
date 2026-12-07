"""Reglas de gestión de usuarios registrados (aprobación, roles y bloqueo).

- Solo un admin aprobado y activo puede aprobar, desactivar o cambiar roles.
- Nunca puede quedar el sistema sin un admin habilitado (protección del último admin).
- Un admin no puede desactivarse ni quitarse el rol a sí mismo (evita quedarse fuera).
- Desactivar, restablecer la contraseña o cambiar el rol incrementa `token_version`:
  las sesiones abiertas de ese usuario dejan de valer de inmediato.
- Módulo CRM: cada cambio deja un evento en `audit_events` dentro de la misma transacción y, en
  PostgreSQL, el trigger `app_users_20_guard` vuelve a comprobar las reglas en la base.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.constants import UserRole
from app.core.logbus import get_logger
from app.core.passwords import generate_temporary_password, hash_password
from app.crm.audit import Actor, add_event
from app.models import AppUser

log = get_logger("users")


class AccountRuleError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 409) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def _enabled_admin_ids(db: Session) -> list[uuid.UUID]:
    """Admins habilitados, bloqueando sus filas (FOR UPDATE en PostgreSQL) hasta el commit.

    Así dos admins que se desactivan mutuamente al mismo tiempo no dejan el sistema sin admins.
    """
    stmt = (
        select(AppUser.id)
        .where(AppUser.role == UserRole.ADMIN, AppUser.is_approved.is_(True), AppUser.is_active.is_(True))
        .with_for_update()
    )
    return list(db.scalars(stmt))


def has_any_admin(db: Session) -> bool:
    return db.scalar(select(AppUser.id).where(AppUser.role == UserRole.ADMIN).limit(1)) is not None


def _guard_admin_removal(db: Session, target: AppUser, actor: AppUser, action: str) -> None:
    if target.id == actor.id:
        raise AccountRuleError("SELF_LOCKOUT", f"No puedes {action} tu propia cuenta de administrador")
    if target.role == UserRole.ADMIN and target.can_access:
        admins = _enabled_admin_ids(db)
        if len(admins) <= 1 and target.id in admins:
            raise AccountRuleError("LAST_ADMIN", "Debe quedar al menos un administrador habilitado")


def approve(db: Session, target: AppUser, actor: AppUser, role: UserRole | None = None) -> AppUser:
    if role is not None and role != target.role:
        if target.role == UserRole.ADMIN:
            _guard_admin_removal(db, target, actor, "quitar el rol de admin a")
        target.role = role
    newly_approved = not target.is_approved
    if not target.is_approved:
        target.is_approved = True
        target.approved_by = actor.id
        target.approved_at = datetime.now(timezone.utc)
    target.is_active = True
    add_event(
        db,
        "user.approve",
        actor=Actor.user(actor),
        entity_type="user",
        entity_id=target.id,
        summary=f"{target.email} aprobado con rol {target.role.value}" if newly_approved
        else f"{target.email}: aprobación confirmada (rol {target.role.value})",
        details={"email": target.email, "role": target.role.value, "newly_approved": newly_approved},
    )
    db.commit()
    db.refresh(target)
    log.info("Usuario aprobado: %s (rol %s) por %s", target.email, target.role.value, actor.email)
    return target


def deactivate(db: Session, target: AppUser, actor: AppUser) -> AppUser:
    _guard_admin_removal(db, target, actor, "desactivar")
    if target.is_active:
        target.is_active = False
        target.token_version += 1
        add_event(
            db, "user.deactivate", actor=Actor.user(actor), entity_type="user", entity_id=target.id,
            summary=f"Acceso suspendido: {target.email}", details={"email": target.email},
        )
        db.commit()
        db.refresh(target)
        log.warning("Acceso suspendido: %s por %s", target.email, actor.email)
    return target


def activate(db: Session, target: AppUser, actor: AppUser) -> AppUser:
    if not target.is_approved:
        raise AccountRuleError("PENDING_APPROVAL", "La cuenta aún no está aprobada: apruébala primero", 409)
    if not target.is_active:
        target.is_active = True
        add_event(
            db, "user.activate", actor=Actor.user(actor), entity_type="user", entity_id=target.id,
            summary=f"Acceso reactivado: {target.email}", details={"email": target.email},
        )
        db.commit()
        db.refresh(target)
        log.info("Acceso reactivado: %s por %s", target.email, actor.email)
    return target


def change_role(db: Session, target: AppUser, actor: AppUser, role: UserRole) -> AppUser:
    if role == target.role:
        return target
    if target.role == UserRole.ADMIN:
        _guard_admin_removal(db, target, actor, "quitar el rol de admin a")
    previous = target.role
    target.role = role
    target.token_version += 1
    add_event(
        db, "user.role_change", actor=Actor.user(actor), entity_type="user", entity_id=target.id,
        summary=f"Rol de {target.email}: {previous.value} → {role.value}",
        details={"email": target.email, "from": previous.value, "to": role.value},
    )
    db.commit()
    db.refresh(target)
    log.info("Rol de %s: %s → %s (por %s)", target.email, previous.value, role.value, actor.email)
    return target


def reset_password(db: Session, target: AppUser, actor: AppUser) -> str:
    temporary = generate_temporary_password()
    target.password_hash = hash_password(temporary)
    target.token_version += 1
    add_event(
        db, "user.reset_password", actor=Actor.user(actor), entity_type="user", entity_id=target.id,
        summary=f"Contraseña temporal generada para {target.email}", details={"email": target.email},
    )
    db.commit()
    log.warning("Contraseña restablecida para %s por %s", target.email, actor.email)
    return temporary


def reject_pending(db: Session, target: AppUser, actor: AppUser) -> None:
    if target.is_approved or target.approved_at is not None:
        raise AccountRuleError(
            "ALREADY_APPROVED", "Solo se eliminan solicitudes pendientes; para cuentas aprobadas usa desactivar"
        )
    add_event(
        db, "user.reject", actor=Actor.user(actor), entity_type="user", entity_id=target.id,
        summary=f"Solicitud de acceso rechazada: {target.email}", details={"email": target.email},
    )
    db.delete(target)
    db.commit()
    log.info("Solicitud de acceso rechazada: %s por %s", target.email, actor.email)


def enable_maintenance(db: Session) -> None:
    """Modo mantenimiento solo para esta transacción (PostgreSQL): permite crear un admin sin aprobador.

    Lo usan la CLI y el arranque del primer admin; la API nunca lo activa.
    """
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT set_config('publicity_ton.maintenance', 'on', true)"))


def create_admin(
    db: Session, *, email: str, full_name: str, password: str, audit_actor: Actor | None = None
) -> AppUser:
    """Crea (o promueve) un admin aprobado. Usado por el bootstrap y por la CLI."""
    enable_maintenance(db)
    user = db.scalar(select(AppUser).where(AppUser.email == email))
    now = datetime.now(timezone.utc)
    if user is None:
        user = AppUser(
            email=email,
            full_name=full_name,
            password_hash=hash_password(password),
            role=UserRole.ADMIN,
            is_approved=True,
            is_active=True,
            approved_at=now,
        )
        db.add(user)
    else:
        user.full_name = full_name or user.full_name
        user.password_hash = hash_password(password)
        user.role = UserRole.ADMIN
        user.is_approved = True
        user.is_active = True
        user.approved_at = user.approved_at or now
        user.token_version += 1
    db.flush()
    add_event(
        db, "user.admin_enabled", actor=audit_actor or Actor.cli(), entity_type="user", entity_id=user.id,
        summary=f"Administrador habilitado: {user.email}", details={"email": user.email},
    )
    db.commit()
    db.refresh(user)
    log.warning("Administrador habilitado: %s", user.email)
    return user
