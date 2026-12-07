"""Autenticación con el formato del antiguo CRM (/api/crm/auth/*).

Usa exactamente la misma lógica, límites de intentos y usuarios que /api/auth: solo cambia la
forma de la respuesta (`accessToken`, `user` en camelCase, roles en mayúsculas).
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.crm import CRM_PREFIX
from app.crm.compat import crm_user
from app.crm.schemas import CrmChangePasswordIn, CrmLoginIn, CrmRequestAccessIn
from app.database import get_db
from app.models import AppUser
from app.routers import auth as backend_auth
from app.schemas.auth import ChangePasswordIn, LoginIn, RegisterIn
from app.security import get_current_user

router = APIRouter(prefix=f"{CRM_PREFIX}/auth", tags=["CRM · auth"])


def _token_payload(token) -> dict:  # type: ignore[no-untyped-def]
    return {
        "accessToken": token.access_token,
        "tokenType": "Bearer",
        "expiresIn": token.expires_in,  # segundos
        "user": crm_user(token.user),
    }


@router.post("/login", summary="Iniciar sesión (solo cuentas aprobadas y activas)")
def crm_login(payload: CrmLoginIn, request: Request, db: Session = Depends(get_db)) -> dict:
    token = backend_auth.login(LoginIn(email=payload.email, password=payload.password), request, db)
    return _token_payload(token)


@router.get("/me", summary="Usuario de la sesión")
def crm_me(user: AppUser = Depends(get_current_user)) -> dict:
    return {"user": crm_user(user)}


@router.post("/change-password", summary="Cambiar la contraseña (devuelve un token nuevo)")
def crm_change_password(
    payload: CrmChangePasswordIn,
    user: AppUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    token = backend_auth.change_password(
        ChangePasswordIn(current_password=payload.current_password, new_password=payload.new_password), user, db
    )
    # El backend cierra las demás sesiones al cambiar la contraseña: se entrega el token nuevo
    return {"status": "ok", "message": "Contraseña actualizada", "accessToken": token.access_token}


@router.post("/request-access", status_code=status.HTTP_202_ACCEPTED, summary="Solicitar acceso (queda pendiente)")
def crm_request_access(payload: CrmRequestAccessIn, request: Request, db: Session = Depends(get_db)) -> JSONResponse:
    backend_auth.register(
        RegisterIn(full_name=payload.full_name, email=payload.email, password=payload.password), request, db
    )
    return JSONResponse(
        {"status": "pending", "message": "Solicitud recibida. Un administrador debe aprobar tu acceso."},
        status_code=status.HTTP_202_ACCEPTED,
    )
