"""Errores de la API con un código estable (`detail.code`) y un mensaje legible."""

from __future__ import annotations

from fastapi import HTTPException

from sqlalchemy.exc import DBAPIError


def api_error(status_code: int, code: str, message: str, *, headers: dict[str, str] | None = None) -> HTTPException:
    """HTTPException con `detail = {"code": ..., "message": ...}`."""
    return HTTPException(status_code, detail={"code": code, "message": message}, headers=headers)


def constraint_name(exc: DBAPIError) -> str | None:
    """Nombre de la restricción violada (PostgreSQL) o una pista equivalente (SQLite)."""
    orig = getattr(exc, "orig", None)
    diag = getattr(orig, "diag", None)
    name = getattr(diag, "constraint_name", None)
    if name:
        return name
    message = str(orig or exc)
    # SQLite: "UNIQUE constraint failed: company_contacts.nit" / "CHECK constraint failed: ck_..."
    if "UNIQUE constraint failed:" in message:
        columns = message.split("UNIQUE constraint failed:", 1)[1].strip()
        table, _, column = columns.split(",")[0].partition(".")
        return f"uq_{table}_{column}"
    if "CHECK constraint failed:" in message:
        return message.split("CHECK constraint failed:", 1)[1].strip().split()[0]
    return None


def db_error_message(exc: DBAPIError) -> str:
    orig = getattr(exc, "orig", None)
    diag = getattr(orig, "diag", None)
    primary = getattr(diag, "message_primary", None)
    return primary or str(orig or exc).splitlines()[0]
