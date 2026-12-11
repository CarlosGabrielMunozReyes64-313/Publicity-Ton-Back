from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter
from sqlalchemy import text

from app.config import settings
from app.constants import EXTRACTORS, SERVICE_ORIGINS, SERVICE_TYPES, WEBHOOK_ORIGINS
from app.core import classify
from app.core.orchestrator import orchestrator
from app.database import describe_layout, engine, optout_engine

router = APIRouter(prefix="/api", tags=["meta"])


def _ping(target) -> bool:  # type: ignore[no-untyped-def]
    try:
        with target.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


@router.get("/health", summary="Estado del servidor y de las bases de datos")
def health() -> dict:
    db_ok = _ping(engine)
    optout_ok = _ping(optout_engine)
    return {
        "status": "ok" if db_ok and optout_ok else "degraded",
        "database": "ok" if db_ok else "error",
        "optout_database": "ok" if optout_ok else "error",
        "version": settings.version,
        "time": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }


@router.get("/meta", summary="Catálogos y configuración pública para el frontend")
def meta() -> dict:
    return {
        "server_time": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "public_base_url": settings.public_base_url or None,
        "cors": {
            "allow_all": settings.cors_allow_all,
            "origins": list(settings.cors_origins),
            "origin_regex": None if settings.cors_allow_all else settings.cors_origin_regex,
        },
        "app": settings.app_name,
        "version": settings.version,
        "admin_auth_enabled": bool(settings.admin_api_key),
        "user_auth": {
            "self_registration": settings.allow_self_registration,
            "token_ttl_minutes": settings.auth_token_ttl_minutes,
        },
        "database": {
            "dialect": describe_layout()["dialect"],
            "optout_mode": describe_layout()["optout_mode"],
            "db_triggers": describe_layout()["db_triggers"],
        },
        "optout": {"public_unsubscribe_enabled": settings.optout_public_unsubscribe_enabled},
        "crm": {
            "enabled": True,
            "prefix": "/api/crm",
            "enforce_on_ingest": settings.optout_enforce_on_ingest,
            "block_company_domains": settings.optout_block_company_domains,
            "signed_webhook_enabled": bool(settings.suppression_webhook_secret),
        },
        "origins": list(SERVICE_ORIGINS),
        "webhook_origins": list(WEBHOOK_ORIGINS),
        "service_types": list(SERVICE_TYPES),
        "extractors": list(EXTRACTORS),
        "scrape_running": orchestrator.is_running,
        # Clasificación de contactos: nombres de países y sectores para el panel
        "classification": classify.catalog(),
        "defaults": {
            "batch_size": settings.default_batch_size,
            "max_batch_size": settings.max_batch_size,
            "max_urls_per_job": settings.max_urls_per_job,
            "respect_robots_txt": settings.respect_robots_txt,
            "gemini_model": settings.gemini_default_model,
            "gemini_base_url": settings.gemini_base_url,
            "dify_url": settings.dify_default_url,
            "coze_url": settings.coze_default_url,
            "max_service_failures": settings.max_service_failures,
            "auto_reset_daily_limits": settings.auto_reset_daily_limits,
        },
    }
