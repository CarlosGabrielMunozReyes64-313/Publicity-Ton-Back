"""Gestión de cuotas diarias de los servicios (reinicio manual y automático)."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.core.logbus import get_logger
from app.models import AgentService

log = get_logger("services")

try:  # zoneinfo puede no tener datos en Windows sin el paquete `tzdata`
    from zoneinfo import ZoneInfo

    _TZ = ZoneInfo(settings.quota_reset_timezone)
except Exception:  # pragma: no cover
    _TZ = timezone.utc


def today_key() -> str:
    return datetime.now(_TZ).strftime("%Y-%m-%d")


def reset_service_quota(service: AgentService, *, clear_counter: bool = True) -> None:
    service.daily_limit_reached = False
    service.limit_reached_at = None
    service.consecutive_failures = 0
    service.last_error = None
    if clear_counter:
        service.requests_count = 0
    service.quota_date = today_key()


def refresh_daily_limits(db: Session) -> int:
    """Reinicia contadores diarios cuando cambia el día. Devuelve cuántos servicios se reiniciaron."""
    today = today_key()
    services = db.execute(select(AgentService).where(
        (AgentService.quota_date.is_(None)) | (AgentService.quota_date != today)
    )).scalars().all()
    changed = 0
    for service in services:
        if settings.auto_reset_daily_limits:
            reset_service_quota(service)
        else:
            service.requests_count = 0
            service.quota_date = today
        changed += 1
    if changed:
        db.commit()
        if settings.auto_reset_daily_limits:
            log.info("Nuevo día (%s): cuotas diarias reiniciadas en %d servicio(s)", today, changed)
    return changed
