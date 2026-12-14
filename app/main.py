"""Punto de entrada de Publicity-Ton-Back (FastAPI) con el módulo CRM integrado."""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.config import auth_secret_from_env, get_webhook_api_keys, settings, webhook_key_from_env
from app.core.backfill import start_background_backfill, stop_background_backfill
from app.mail import engine as mail_engine
from app.mail.router import public_router as mail_public_router, router as mail_router
from app.chat.router import public_router as chat_public_router, router as chat_router
from app.core.logbus import get_logger, install_log_capture, install_shutdown_signal_hook, logbus
from app.core.orchestrator import orchestrator
from app.crm import CRM_LEGACY_PREFIXES, CRM_PREFIX
from app.crm.context import RequestContextMiddleware, SecurityHeadersMiddleware
from app.crm.errors import crm_http_exception_handler, crm_validation_exception_handler
from app.crm.routers import include_crm_routers
from app.database import describe_layout, init_db, is_postgres
from app.routers import (
    auth,
    company_contacts,
    contacts,
    items,
    logs,
    meta,
    optout,
    scrape,
    services,
    stats,
    users,
    webhook,
)

logger = get_logger("server")
http_logger = get_logger("http")
crm_logger = get_logger("crm")

# Rutas que el panel consulta periódicamente: no se registran salvo que fallen
_QUIET_GET_PREFIXES = (
    "/api/logs",
    "/api/scrape/status",
    "/api/health",
    "/api/meta",
    "/api/stats",
)
_QUIET_GET_EXACT = {"/api/contacts", "/api/services"}


@asynccontextmanager
async def lifespan(_app: FastAPI):
    install_log_capture()
    logbus.bind_loop(asyncio.get_running_loop())
    install_shutdown_signal_hook()
    init_db()
    keys = get_webhook_api_keys()
    layout = describe_layout()
    logger.info("Publicity-Ton %s iniciado. Base de datos: %s", settings.version, layout["main"])
    if layout["optout_mode"] == "schema":
        logger.info(
            "Lista de exclusión: esquema `optout` en la misma base (conexión propia)%s",
            " con triggers entre bloques" if layout["db_triggers"] else "",
        )
    else:
        logger.info("Lista de exclusión en base separada: %s (propagación desde la app)", layout["optout"])
    if is_postgres() and not auth_secret_from_env():
        logger.warning("Define AUTH_JWT_SECRET: sin ella las sesiones se cierran en cada despliegue")
    if is_postgres() and not settings.admin_api_key:
        logger.warning("ADMIN_API_KEY vacía: el panel de scraping queda abierto. Defínela en producción.")
    if not webhook_key_from_env():
        logger.warning("X-API-Key del webhook guardada en %s", settings.webhook_key_file)
    logger.info("Webhook listo en POST /api/webhook/ingest (%d clave(s) válidas)", len(keys))
    if settings.admin_api_key:
        logger.info("Protección de administración activa (X-Admin-Key)")
    crm_logger.info(
        "Módulo CRM integrado en %s (alias %s). Lista de exclusión en la ingesta: %s · dominios de empresa: %s",
        CRM_PREFIX,
        ", ".join(CRM_LEGACY_PREFIXES),
        "activa" if settings.optout_enforce_on_ingest else "DESACTIVADA",
        "sí" if settings.optout_block_company_domains else "no",
    )
    if not settings.optout_enforce_on_ingest:
        crm_logger.warning("OPTOUT_ENFORCE_ON_INGEST=false: el webhook y el scraper NO consultan la lista de exclusión")
    if settings.suppression_webhook_secret:
        if len(settings.suppression_webhook_secret) < 32:
            crm_logger.warning("SUPPRESSION_WEBHOOK_SECRET tiene menos de 32 caracteres: usa uno más largo")
        crm_logger.info("Webhook de bajas firmado (X-Signature) activo en %s/suppressions/decline", CRM_PREFIX)
    if settings.classify_backfill_on_startup:
        start_background_backfill()
    if settings.mail_engine_enabled:
        mail_engine.start()
    if settings.cors_allow_all:
        logger.warning("CORS abierto a cualquier origen (CORS_ALLOW_ALL=true)")
    else:
        logger.info(
            "CORS: %s%s",
            ", ".join(settings.cors_origins) or "sin orígenes fijos",
            " + orígenes locales/LAN de desarrollo" if settings.cors_origin_regex else "",
        )
    yield
    logger.info("Servidor detenido")
    stop_background_backfill()
    await mail_engine.stop()
    logbus.close_subscribers()
    await orchestrator.shutdown()


class RequestLogMiddleware:
    """Registra cada petición HTTP (método, ruta, estado y duración) en la terminal."""

    def __init__(self, app) -> None:  # type: ignore[no-untyped-def]
        self.app = app

    async def __call__(self, scope, receive, send):  # type: ignore[no-untyped-def]
        if scope["type"] != "http" or not settings.log_http_requests:
            await self.app(scope, receive, send)
            return
        method: str = scope["method"]
        path: str = scope["path"]
        started = time.perf_counter()
        logged = False

        def emit(status_code: int) -> None:
            if method == "OPTIONS":
                return
            quiet = (
                not path.startswith("/api")
                or (method == "GET" and (path.startswith(_QUIET_GET_PREFIXES) or path in _QUIET_GET_EXACT))
            )
            if quiet and status_code < 400:
                return
            level = logging.ERROR if status_code >= 500 else logging.WARNING if status_code >= 400 else logging.INFO
            elapsed = (time.perf_counter() - started) * 1000
            query = scope.get("query_string", b"").decode("latin-1")
            # Sin parámetros en rutas con datos personales o secretos (correos, tokens de baja)
            private = (
                path.startswith(("/api/logs", "/api/optout", "/api/auth", CRM_PREFIX) + CRM_LEGACY_PREFIXES)
                or "admin_key" in query
            )
            shown = f"{path}?{query}" if query and not private else path
            http_logger.log(level, "%s %s → %d (%.0f ms)", method, shown, status_code, elapsed)

        async def send_wrapper(message):  # type: ignore[no-untyped-def]
            nonlocal logged
            if message["type"] == "http.response.start" and not logged:
                logged = True
                emit(message["status"])
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception:
            if not logged:
                http_logger.exception("%s %s → 500 (excepción no controlada)", method, path)
            raise


app = FastAPI(
    title="Publicity-Ton",
    description=(
        "API del proyecto Publicity-Ton: recolección, limpieza y almacenamiento privado de contactos "
        "públicos (correos y teléfonos) en una base de datos común. Fuentes: motor interno de scraping "
        "con rotación de 10 en 10 por servicio y webhook para agentes externos (n8n, Dify, Make, Zapier, "
        "Coze, Botpress y Gemini). Incluye el módulo CRM integrado (/api/crm): usuarios con aprobación, "
        "lista de supresión (opt-out) que la ingesta y el scraper respetan, elegibilidad publicitaria y "
        "bitácora de auditoría."
    ),
    version=settings.version,
    lifespan=lifespan,
)
app.add_exception_handler(StarletteHTTPException, crm_http_exception_handler)
app.add_exception_handler(RequestValidationError, crm_validation_exception_handler)

class PrivateNetworkAccessMiddleware:
    """Responde a la verificación de Chrome "Private Network Access".

    Si el panel se abre desde otro origen (por ejemplo un túnel o una IP de la LAN) y llama a un
    backend local, el navegador envía `Access-Control-Request-Private-Network: true` en la
    petición preliminar; sin esta cabecera de respuesta la conexión se bloquea.
    """

    def __init__(self, app) -> None:  # type: ignore[no-untyped-def]
        self.app = app

    async def __call__(self, scope, receive, send):  # type: ignore[no-untyped-def]
        if scope["type"] != "http" or scope["method"] != "OPTIONS":
            await self.app(scope, receive, send)
            return
        wants_pna = any(
            name == b"access-control-request-private-network" for name, _ in scope.get("headers", [])
        )
        if not wants_pna:
            await self.app(scope, receive, send)
            return

        async def send_wrapper(message):  # type: ignore[no-untyped-def]
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers.append((b"access-control-allow-private-network", b"true"))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_wrapper)


# Starlette reciente admite Private Network Access de forma nativa; en versiones anteriores
# se añade la cabecera con PrivateNetworkAccessMiddleware.
_NATIVE_PNA = "allow_private_network" in inspect.signature(CORSMiddleware.__init__).parameters

app.add_middleware(RequestLogMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"] if settings.cors_allow_all else settings.cors_origins,
    allow_origin_regex=None if settings.cors_allow_all else settings.cors_origin_regex,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition"],
    max_age=600,
    **({"allow_private_network": True} if _NATIVE_PNA else {}),
)
if not _NATIVE_PNA:
    app.add_middleware(PrivateNetworkAccessMiddleware)
app.add_middleware(SecurityHeadersMiddleware, crm_prefixes=(CRM_PREFIX,) + CRM_LEGACY_PREFIXES)
# El más externo: IP, User-Agent y X-Request-ID disponibles para la auditoría en toda la petición
app.add_middleware(RequestContextMiddleware)

# Rutas existentes (se mantienen)
app.include_router(items.router)

# Sistema de contactos
app.include_router(meta.router)
app.include_router(stats.router)
app.include_router(contacts.router)
app.include_router(scrape.router)
app.include_router(webhook.router)
app.include_router(services.router)
app.include_router(logs.router)

# Usuarios registrados, contactos empresariales y lista de exclusión (PostgreSQL)
app.include_router(auth.router)
app.include_router(users.router)
app.include_router(company_contacts.router)
app.include_router(optout.router)

# Rutas de envío de correos (panel /api/mail + botones públicos /api/mail/r/{token})
app.include_router(mail_router)
app.include_router(mail_public_router)

# Chats de WhatsApp y Telegram (panel /api/chat + webhooks públicos verificados)
app.include_router(chat_router)
app.include_router(chat_public_router)

# Módulo CRM integrado (antes microservicio Node/Prisma): /api/crm/* + alias /api/suppressions, /api/admin/users
include_crm_routers(app)


@app.get("/")
def inicio():
    return {
        "mensaje": "¡Bienvenido a Publicity-Ton!",
        "docs": "/docs",
        "webhook": "POST /api/webhook/ingest (cabecera X-API-Key)",
        "login": "POST /api/auth/login",
        "crm": CRM_PREFIX,
    }
