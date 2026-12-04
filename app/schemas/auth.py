"""Esquemas de autenticación de usuarios registrados."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from app.schemas.common import Email
from app.schemas.user import UserOut


class LoginIn(BaseModel):
    email: Email
    password: str = Field(min_length=1, max_length=128)


class TokenOut(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int = Field(description="Segundos de validez del token")
    user: UserOut


class RegisterIn(BaseModel):
    full_name: str = Field(min_length=2, max_length=150)
    email: Email
    password: str = Field(min_length=1, max_length=128)


class RegisterOut(BaseModel):
    status: Literal["pending_approval"] = "pending_approval"
    message: str


class ChangePasswordIn(BaseModel):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=1, max_length=128)


class BootstrapAdminIn(BaseModel):
    full_name: str = Field(min_length=2, max_length=150)
    email: Email
    password: str = Field(min_length=1, max_length=128)
