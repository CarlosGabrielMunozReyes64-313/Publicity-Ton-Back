"""Errores con el formato del CRM en sus rutas.

El CRM respondía `{"error": {"code", "message", "details"}}`; el backend responde
`{"detail": {"code", "message"}}`. En /api/crm/*, /api/suppressions/* y /api/admin/users/* se
envían los dos para que funcionen tanto los clientes del CRM como el panel del backend.
En el resto de rutas no cambia nada.
"""

from __future__ import annotations

from typing import Any

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.crm import CRM_LEGACY_PREFIXES, CRM_PREFIX

# Códigos del backend → códigos que usaba el CRM
CODE_MAP = {
    "ACCOUNT_DISABLED": "ACCESS_REVOKED",
    "NOT_AUTHENTICATED": "UNAUTHENTICATED",
    "FORBIDDEN_ROLE": "FORBIDDEN",
    "TOO_MANY_ATTEMPTS": "TOO_MANY_REQUESTS",
    "USER_NOT_FOUND": "NOT_FOUND",
    "INVALID_API_KEY": "UNAUTHENTICATED",
}
_STATUS_CODES = {
    400: "BAD_REQUEST",
    401: "UNAUTHENTICATED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    409: "CONFLICT",
    413: "PAYLOAD_TOO_LARGE",
    422: "VALIDATION_ERROR",
    429: "TOO_MANY_REQUESTS",
    503: "SERVICE_UNAVAILABLE",
}


def is_crm_path(path: str) -> bool:
    return path == CRM_PREFIX or path.startswith(CRM_PREFIX + "/") or path.startswith(CRM_LEGACY_PREFIXES)


def _error_body(status_code: int, detail: Any) -> dict[str, Any]:
    if isinstance(detail, dict) and "code" in detail:
        code = CODE_MAP.get(str(detail["code"]), str(detail["code"]))
        return {"code": code, "message": detail.get("message", ""), "details": detail.get("details")}
    message = detail if isinstance(detail, str) else "Error"
    return {"code": _STATUS_CODES.get(status_code, "ERROR"), "message": message, "details": None}


async def crm_http_exception_handler(request: Request, exc: StarletteHTTPException):  # type: ignore[no-untyped-def]
    if not is_crm_path(request.url.path):
        return await http_exception_handler(request, exc)
    detail = exc.detail if exc.detail is not None else "Error"
    if exc.status_code == 404 and detail == "Not Found":
        detail = {"code": "NOT_FOUND", "message": "Ruta no encontrada"}
    return JSONResponse(
        {"error": _error_body(exc.status_code, detail), "detail": jsonable_encoder(detail)},
        status_code=exc.status_code,
        headers=getattr(exc, "headers", None),
    )


async def crm_validation_exception_handler(request: Request, exc: RequestValidationError):  # type: ignore[no-untyped-def]
    if not is_crm_path(request.url.path):
        return await request_validation_exception_handler(request, exc)
    errors = jsonable_encoder(exc.errors())
    details = [
        {"path": ".".join(str(part) for part in error.get("loc", ()) if part not in ("body", "query", "path")),
         "message": error.get("msg", "")}
        for error in errors
    ]
    return JSONResponse(
        {"error": {"code": "VALIDATION_ERROR", "message": "Datos inválidos", "details": details}, "detail": errors},
        status_code=422,
    )
