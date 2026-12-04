"""Esquemas de usuarios registrados (app_users)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.constants import UserRole
from app.schemas.common import Email

UserStatus = Literal["pending", "active", "disabled"]


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    full_name: str
    email: str
    role: UserRole
    status: UserStatus = Field(description="pending: espera aprobación · active: con acceso · disabled: suspendido")
    is_approved: bool
    is_active: bool
    approved_by: uuid.UUID | None
    approved_at: datetime | None
    last_login_at: datetime | None
    created_at: datetime
    updated_at: datetime


class UserPage(BaseModel):
    items: list[UserOut]
    total: int
    page: int
    page_size: int
    pages: int
    pending: int = Field(description="Solicitudes pendientes de aprobación (total, sin filtros)")


class UserCreate(BaseModel):
    """Alta directa por un admin: la cuenta queda aprobada."""

    full_name: str = Field(min_length=2, max_length=150)
    email: Email
    role: UserRole = UserRole.VIEWER
    password: str | None = Field(
        default=None, max_length=128, description="Si se omite, se genera una contraseña temporal"
    )


class UserUpdate(BaseModel):
    full_name: str | None = Field(default=None, min_length=2, max_length=150)
    role: UserRole | None = None


class ApproveIn(BaseModel):
    role: UserRole | None = Field(default=None, description="Rol con el que se aprueba (opcional)")


class UserWithPassword(BaseModel):
    user: UserOut
    temporary_password: str | None = Field(
        default=None, description="Se muestra UNA sola vez. Pídele al usuario que la cambie al entrar."
    )
