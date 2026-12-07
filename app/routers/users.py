"""Gestión de usuarios registrados. Exclusivo para administradores aprobados y activos."""

from __future__ import annotations

import math
import uuid
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core import accounts
from app.core.errors import api_error
from app.core.passwords import generate_temporary_password, hash_password, password_problems
from app.crm.audit import Actor, add_event
from app.database import get_db
from app.models import AppUser
from app.schemas.user import ApproveIn, UserCreate, UserOut, UserPage, UserUpdate, UserWithPassword
from app.security import require_approved_admin

router = APIRouter(prefix="/api/users", tags=["users (admin)"])

StatusFilter = Literal["pending", "active", "disabled", "all"]


def _get_user(db: Session, user_id: uuid.UUID) -> AppUser:
    user = db.get(AppUser, user_id)
    if user is None:
        raise api_error(status.HTTP_404_NOT_FOUND, "USER_NOT_FOUND", "Usuario no encontrado")
    return user


def _rule(exc: accounts.AccountRuleError):  # type: ignore[no-untyped-def]
    return api_error(exc.status_code, exc.code, exc.message)


@router.get("", response_model=UserPage, summary="Listar usuarios (filtra pendientes de aprobación)")
def list_users(
    status_filter: StatusFilter = Query("all", alias="status"),
    q: str | None = Query(None, max_length=120, description="Busca por nombre o correo"),
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=200),
    _admin: AppUser = Depends(require_approved_admin),
    db: Session = Depends(get_db),
) -> UserPage:
    stmt = select(AppUser)
    if status_filter == "pending":
        stmt = stmt.where(AppUser.is_approved.is_(False))
    elif status_filter == "active":
        stmt = stmt.where(AppUser.is_approved.is_(True), AppUser.is_active.is_(True))
    elif status_filter == "disabled":
        stmt = stmt.where(AppUser.is_approved.is_(True), AppUser.is_active.is_(False))
    if q and q.strip():
        like = f"%{q.strip().lower()}%"
        stmt = stmt.where(or_(func.lower(AppUser.full_name).like(like), AppUser.email.like(like)))
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = db.scalars(
        stmt.order_by(AppUser.is_approved, AppUser.created_at.desc()).offset((page - 1) * page_size).limit(page_size)
    ).all()
    pending = db.scalar(select(func.count(AppUser.id)).where(AppUser.is_approved.is_(False))) or 0
    return UserPage(
        items=[UserOut.model_validate(row) for row in rows],
        total=total,
        page=page,
        page_size=page_size,
        pages=max(1, math.ceil(total / page_size)),
        pending=pending,
    )


@router.post(
    "",
    response_model=UserWithPassword,
    status_code=status.HTTP_201_CREATED,
    summary="Crear un usuario ya aprobado",
)
def create_user(
    payload: UserCreate,
    admin: AppUser = Depends(require_approved_admin),
    db: Session = Depends(get_db),
) -> UserWithPassword:
    temporary: str | None = None
    password = payload.password
    if password is None:
        password = temporary = generate_temporary_password()
    else:
        problems = password_problems(password, email=payload.email)
        if problems:
            raise api_error(422, "WEAK_PASSWORD", "La contraseña " + "; ".join(problems))
    user = AppUser(
        full_name=payload.full_name.strip(),
        email=payload.email,
        password_hash=hash_password(password),
        role=payload.role,
        is_approved=True,
        is_active=True,
        approved_by=admin.id,
        approved_at=datetime.now(timezone.utc),
    )
    db.add(user)
    try:
        db.flush()
        add_event(
            db, "user.create", actor=Actor.user(admin), entity_type="user", entity_id=user.id,
            summary=f"Cuenta creada y aprobada: {user.email} ({user.role.value})",
            details={"email": user.email, "role": user.role.value, "temporary_password": password is temporary},
        )
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise api_error(status.HTTP_409_CONFLICT, "EMAIL_TAKEN", "Ya existe una cuenta con ese correo") from exc
    db.refresh(user)
    accounts.log.info("Usuario creado por %s: %s (%s)", admin.email, user.email, user.role.value)
    return UserWithPassword(user=UserOut.model_validate(user), temporary_password=temporary)


@router.get("/{user_id}", response_model=UserOut, summary="Detalle de un usuario")
def get_user(
    user_id: uuid.UUID,
    _admin: AppUser = Depends(require_approved_admin),
    db: Session = Depends(get_db),
) -> AppUser:
    return _get_user(db, user_id)


@router.post("/{user_id}/approve", response_model=UserOut, summary="Aprobar acceso (opcional: asignar rol)")
def approve_user(
    user_id: uuid.UUID,
    payload: ApproveIn | None = None,
    admin: AppUser = Depends(require_approved_admin),
    db: Session = Depends(get_db),
) -> AppUser:
    target = _get_user(db, user_id)
    try:
        return accounts.approve(db, target, admin, role=payload.role if payload else None)
    except accounts.AccountRuleError as exc:
        db.rollback()
        raise _rule(exc) from exc


@router.post("/{user_id}/deactivate", response_model=UserOut, summary="Suspender acceso (cierra sus sesiones)")
def deactivate_user(
    user_id: uuid.UUID,
    admin: AppUser = Depends(require_approved_admin),
    db: Session = Depends(get_db),
) -> AppUser:
    target = _get_user(db, user_id)
    try:
        return accounts.deactivate(db, target, admin)
    except accounts.AccountRuleError as exc:
        db.rollback()
        raise _rule(exc) from exc


@router.post("/{user_id}/activate", response_model=UserOut, summary="Reactivar acceso de una cuenta aprobada")
def activate_user(
    user_id: uuid.UUID,
    admin: AppUser = Depends(require_approved_admin),
    db: Session = Depends(get_db),
) -> AppUser:
    target = _get_user(db, user_id)
    try:
        return accounts.activate(db, target, admin)
    except accounts.AccountRuleError as exc:
        db.rollback()
        raise _rule(exc) from exc


@router.patch("/{user_id}", response_model=UserOut, summary="Editar nombre o rol")
def update_user(
    user_id: uuid.UUID,
    payload: UserUpdate,
    admin: AppUser = Depends(require_approved_admin),
    db: Session = Depends(get_db),
) -> AppUser:
    target = _get_user(db, user_id)
    try:
        if payload.full_name is not None:
            target.full_name = payload.full_name.strip()
            db.commit()
        if payload.role is not None:
            accounts.change_role(db, target, admin, payload.role)
    except accounts.AccountRuleError as exc:
        db.rollback()
        raise _rule(exc) from exc
    db.refresh(target)
    return target


@router.post(
    "/{user_id}/reset-password",
    response_model=UserWithPassword,
    summary="Generar una contraseña temporal (cierra sus sesiones)",
)
def reset_user_password(
    user_id: uuid.UUID,
    admin: AppUser = Depends(require_approved_admin),
    db: Session = Depends(get_db),
) -> UserWithPassword:
    target = _get_user(db, user_id)
    temporary = accounts.reset_password(db, target, admin)
    db.refresh(target)
    return UserWithPassword(user=UserOut.model_validate(target), temporary_password=temporary)


@router.delete(
    "/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Rechazar una solicitud pendiente (las cuentas aprobadas se desactivan, no se borran)",
)
def reject_user(
    user_id: uuid.UUID,
    admin: AppUser = Depends(require_approved_admin),
    db: Session = Depends(get_db),
) -> Response:
    target = _get_user(db, user_id)
    try:
        accounts.reject_pending(db, target, admin)
    except accounts.AccountRuleError as exc:
        db.rollback()
        raise _rule(exc) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)
