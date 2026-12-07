"""Rutas del módulo CRM.

    /api/crm                     información del módulo
    /api/crm/auth/*              login, me, change-password, request-access (formato del CRM)
    /api/crm/admin/users/*       gestión de usuarios (solo ADMIN)
    /api/crm/suppressions/*      bajas: decline (sesión, enlace firmado, webhook HMAC), import, listado, check
    /api/crm/eligibility*        getMarketingEligibility / filterSendableEmails
    /api/crm/compliance/*        consulta previa de contactos, re-sincronización, depuración
    /api/crm/audit               bitácora de auditoría (solo ADMIN)
    /api/crm/summary             resumen para el panel

Alias con las rutas originales del microservicio (mismo comportamiento, ocultas en /docs):
    /api/suppressions/*  ·  /api/admin/users/*
"""

from fastapi import FastAPI

from app.crm import CRM_PREFIX


def include_crm_routers(app: FastAPI) -> None:
    from app.crm.routers import admin_users, auth, compliance, suppressions

    app.include_router(compliance.info_router)
    app.include_router(auth.router)
    app.include_router(admin_users.build_router(f"{CRM_PREFIX}/admin/users"))
    app.include_router(admin_users.build_router("/api/admin/users", legacy=True))
    app.include_router(suppressions.build_router(f"{CRM_PREFIX}/suppressions"))
    app.include_router(suppressions.build_router("/api/suppressions", legacy=True))
    app.include_router(compliance.router)
