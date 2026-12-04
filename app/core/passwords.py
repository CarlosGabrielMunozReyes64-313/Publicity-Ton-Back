"""Contraseñas: hash Argon2id (argon2-cffi) y política mínima."""

from __future__ import annotations

import secrets
import string

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from app.config import settings

# Parámetros por defecto de argon2-cffi (perfil RFC 9106 de bajo consumo de memoria)
_hasher = PasswordHasher()
_DUMMY_HASH = _hasher.hash("publicity-ton/dummy-password")


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def burn_verification(password: str) -> None:
    """Gasta el mismo tiempo que una verificación real (evita adivinar correos por tiempo)."""
    verify_password(_DUMMY_HASH, password)


def needs_rehash(password_hash: str) -> bool:
    try:
        return _hasher.check_needs_rehash(password_hash)
    except InvalidHashError:
        return True


def password_problems(password: str, *, email: str | None = None) -> list[str]:
    """Lista de incumplimientos de la política (vacía si la contraseña es aceptable)."""
    problems: list[str] = []
    if len(password) < settings.password_min_length:
        problems.append(f"debe tener al menos {settings.password_min_length} caracteres")
    if len(password) > 128:
        problems.append("no puede superar 128 caracteres")
    if not any(ch.isalpha() for ch in password) or not any(ch.isdigit() for ch in password):
        problems.append("debe combinar letras y números")
    if len(set(password)) < 4:
        problems.append("es demasiado repetitiva")
    if email:
        local = email.split("@", 1)[0].lower()
        if len(local) >= 4 and local in password.lower():
            problems.append("no debe contener tu correo")
    return problems


def generate_temporary_password(length: int = 16) -> str:
    alphabet = string.ascii_letters + string.digits
    while True:
        candidate = "".join(secrets.choice(alphabet) for _ in range(length))
        if not password_problems(candidate):
            return candidate
