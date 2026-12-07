"""Gestión de usuarios con el formato del antiguo CRM (solo ADMIN aprobado y activo).

Mismas reglas que /api/users (protección del último admin, sin auto-bloqueo, auditoría, cierre
de sesiones al cambiar rol o contraseña) y, en PostgreSQL, el trigger app_users_20_guard.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Body, Depends, Query, status
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core import accounts
from app.core.errors import api_error
from app.core.normalizer import normalize_email
from app.core.passwords import generate_temporary_password, hash_password, password_problems
from app.crm.audit import Actor, add_event
from app.crm.compat import crm_user, parse_role
from app.crm.schemas import CrmApproveIn, CrmRoleIn, CrmUserCreate
from app.database import get_db
from app.models import AppUser
from app.security import require_approved_admin


def _get(db: Session, user_id: uuid.UUID) -> AppUser:
    user = db.get(AppUser, user_id)
    if user is None:
        raise api_error(status.HTTP_404_NOT_FOUND, "NOT_FOUND", "Usuario no encontrado")
    return user


def _role(value: str | None):  # type: ignore[no-untyped-def]
    try:
        return parse_role(value)
    except ValueError as exc:
        raise api_error(422, "VALIDATION_ERROR", str(exc)) from exc


def _rule(exc: accounts.AccountRuleError):  # type: ignore[no-untyped-def]
    return api_error(exc.status_code, exc.code, exc.message)


def build_router(prefix: str, *, legacy: bool = False) -> APIRouter:
    router = APIRouter(
        prefix=prefix,
        tags=["CRM · usuarios (admin)"],
        include_in_schema=not legacy,
        dependencies=[Depends(require_approved_admin)],
    )

    @router.get("", summary="Listar usuarios (?status=pending|approved|revoked|all)")
    def list_users(
        status_filter: Literal["pending", "approved", "revoked", "all"] = Query("all", alias="status"),
        db: Session = Depends(get_db),
    ) -> dict:
        stmt = select(AppUser)
        if status_filter == "pending":
            stmt = stmt.where(AppUser.is_approved.is_(False), AppUser.is_active.is_(True))
        elif status_filter == "approved":
            stmt = stmt.where(AppUser.is_approved.is_(True), AppUser.is_active.is_(True))
        elif status_filter == "revoked":
            stmt = stmt.where(AppUser.is_active.is_(False))
        users = db.scalars(stmt.order_by(AppUser.is_approved, AppUser.created_at.desc())).all()
        approver_ids = {u.approved_by for u in users if u.approved_by}
        approvers = (
            {a.id: a for a in db.scalars(select(AppUser).where(AppUser.id.in_(approver_ids)))} if approver_ids else {}
        )
        return {"users": [crm_user(u, approvers.get(u.approved_by)) for u in users]}

    @router.post("", status_code=status.HTTP_201_CREATED, summary="Alta por invitación (aprobada salvo approve=false)")
    def create_user(
        payload: CrmUserCreate,
        admin: AppUser = Depends(require_approved_admin),
        db: Session = Depends(get_db),
    ) -> JSONResponse:
        email = normalize_email(payload.email)
        if email is None:
            raise api_error(422, "VALIDATION_ERROR", "Correo electrónico inválido")
        role = _role(payload.role)
        generated = None if payload.password else generate_temporary_password()
        password = payload.password or generated
        problems = password_problems(password, email=email)  # type: ignore[arg-type]
        if problems:
            raise api_error(422, "WEAK_PASSWORD", "La contraseña " + "; ".join(problems))
        now = datetime.now(timezone.utc)
        user = AppUser(
            id=uuid.uuid4(),
            full_name=payload.full_name.strip(),
            email=email,
            password_hash=hash_password(password),  # type: ignore[arg-type]
            role=role,
            is_approved=payload.approve,
            is_active=True,
            approved_by=admin.id if payload.approve else None,
            approved_at=now if payload.approve else None,
        )
        db.add(user)
        add_event(
            db, "user.create", actor=Actor.user(admin), entity_type="user", entity_id=user.id,
            summary=f"Cuenta creada{' y aprobada' if payload.approve else ' (pendiente)'}: {email} ({role.value})",
            details={"email": email, "role": role.value, "approved": payload.approve, "temporary_password": bool(generated)},
        )
        try:
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            raise api_error(status.HTTP_409_CONFLICT, "DUPLICATE", "Ya existe una cuenta con ese correo") from exc
        db.refresh(user)
        body: dict = {"user": crm_user(user)}
        if generated:
            body["temporaryPassword"] = generated
        return JSONResponse(body, status_code=status.HTTP_201_CREATED)

    @router.post("/{user_id}/approve", summary="Otorgar acceso (queda auditado en approved_by / approved_at)")
    def approve_user(
        user_id: uuid.UUID,
        payload: CrmApproveIn | None = Body(default=None),
        admin: AppUser = Depends(require_approved_admin),
        db: Session = Depends(get_db),
    ) -> dict:
        target = _get(db, user_id)
        try:
            user = accounts.approve(db, target, admin, role=_role(payload.role) if payload else None)
        except accounts.AccountRuleError as exc:
            db.rollback()
            raise _rule(exc) from exc
        return {"user": crm_user(user)}

    @router.post("/{user_id}/revoke", summary="Revocar el acceso sin borrar el historial")
    def revoke_user(
        user_id: uuid.UUID, admin: AppUser = Depends(require_approved_admin), db: Session = Depends(get_db)
    ) -> dict:
        target = _get(db, user_id)
        if target.id == admin.id:
            raise api_error(status.HTTP_409_CONFLICT, "SELF_REVOKE", "No puedes revocar tu propio acceso")
        try:
            user = accounts.deactivate(db, target, admin)
        except accounts.AccountRuleError as exc:
            db.rollback()
            raise _rule(exc) from exc
        return {"user": crm_user(user)}

    @router.post("/{user_id}/restore", summary="Devolver el acceso a un usuario revocado")
    def restore_user(
        user_id: uuid.UUID, admin: AppUser = Depends(require_approved_admin), db: Session = Depends(get_db)
    ) -> dict:
        target = _get(db, user_id)
        try:
            user = accounts.activate(db, target, admin)
        except accounts.AccountRuleError as exc:
            db.rollback()
            raise _rule(exc) from exc
        return {"user": crm_user(user)}

    @router.patch("/{user_id}/role", summary="Cambiar el rol")
    def change_role(
        user_id: uuid.UUID,
        payload: CrmRoleIn,
        admin: AppUser = Depends(require_approved_admin),
        db: Session = Depends(get_db),
    ) -> dict:
        target = _get(db, user_id)
        role = _role(payload.role)
        if role is None:
            raise api_error(422, "VALIDATION_ERROR", "role es obligatorio")
        if target.id == admin.id and role.value != "admin":
            raise api_error(status.HTTP_409_CONFLICT, "SELF_DEMOTE", "No puedes quitarte el rol ADMIN a ti mismo")
        try:
            user = accounts.change_role(db, target, admin, role)
        except accounts.AccountRuleError as exc:
            db.rollback()
            raise _rule(exc) from exc
        return {"user": crm_user(user)}

    @router.post("/{user_id}/reset-password", summary="Contraseña temporal (se muestra una sola vez)")
    def reset_password(
        user_id: uuid.UUID, admin: AppUser = Depends(require_approved_admin), db: Session = Depends(get_db)
    ) -> dict:
        target = _get(db, user_id)
        temporary = accounts.reset_password(db, target, admin)
        db.refresh(target)
        return {"user": crm_user(target), "temporaryPassword": temporary}

    return router
