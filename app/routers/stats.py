from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.constants import EXTRACTORS, INTERNAL_ORIGIN, SERVICE_ORIGINS
from app.core.classify import UNKNOWN
from app.database import get_db, get_optout_db
from app.models import AgentService, Contact
from app.models_optout import ExcludedContact
from app.schemas.contact import StatsOut
from app.security import require_admin

router = APIRouter(prefix="/api", tags=["stats"], dependencies=[Depends(require_admin)])


@router.get("/stats", response_model=StatsOut, summary="Métricas de la base de datos común")
def get_stats(db: Session = Depends(get_db), odb: Session = Depends(get_optout_db)) -> StatsOut:
    total = db.scalar(select(func.count(Contact.id))) or 0
    unique_emails = db.scalar(select(func.count(func.distinct(Contact.email)))) or 0
    unique_phones = db.scalar(select(func.count(func.distinct(Contact.phone)))) or 0
    with_email = db.scalar(select(func.count(Contact.id)).where(Contact.email.is_not(None))) or 0
    with_phone = db.scalar(select(func.count(Contact.id)).where(Contact.phone.is_not(None))) or 0
    with_both = db.scalar(
        select(func.count(Contact.id)).where(and_(Contact.email.is_not(None), Contact.phone.is_not(None)))
    ) or 0
    since = datetime.now(timezone.utc) - timedelta(hours=24)
    last_24h = db.scalar(select(func.count(Contact.id)).where(Contact.created_at >= since)) or 0
    last_contact_at = db.scalar(select(func.max(Contact.created_at)))
    if isinstance(last_contact_at, str):  # SQLite puede devolver texto en agregados
        last_contact_at = datetime.fromisoformat(last_contact_at).replace(tzinfo=timezone.utc)
    elif isinstance(last_contact_at, datetime) and last_contact_at.tzinfo is None:
        last_contact_at = last_contact_at.replace(tzinfo=timezone.utc)

    by_origin = {origin: 0 for origin in SERVICE_ORIGINS}
    for origin, count in db.execute(
        select(Contact.service_origin, func.count(Contact.id)).group_by(Contact.service_origin)
    ).all():
        by_origin[origin] = count

    by_extractor = {extractor: 0 for extractor in EXTRACTORS}
    for extractor, count in db.execute(
        select(Contact.extracted_by, func.count(Contact.id))
        .where(Contact.service_origin == INTERNAL_ORIGIN, Contact.extracted_by.is_not(None))
        .group_by(Contact.extracted_by)
    ).all():
        by_extractor[extractor] = count

    by_country: dict[str, int] = {}
    for country, count in db.execute(select(Contact.country, func.count(Contact.id)).group_by(Contact.country)).all():
        by_country[country or UNKNOWN] = by_country.get(country or UNKNOWN, 0) + count
    by_sector: dict[str, int] = {}
    for sector, count in db.execute(select(Contact.sector, func.count(Contact.id)).group_by(Contact.sector)).all():
        by_sector[sector or UNKNOWN] = by_sector.get(sector or UNKNOWN, 0) + count
    pending = db.scalar(select(func.count(Contact.id)).where(Contact.class_source.is_(None))) or 0
    classified = db.scalar(
        select(func.count(Contact.id)).where(or_(Contact.country.is_not(None), Contact.sector.is_not(None)))
    ) or 0

    total_services = db.scalar(select(func.count(AgentService.id))) or 0
    active_services = db.scalar(select(func.count(AgentService.id)).where(AgentService.is_active.is_(True))) or 0
    exhausted_services = db.scalar(
        select(func.count(AgentService.id)).where(
            AgentService.is_active.is_(True), AgentService.daily_limit_reached.is_(True)
        )
    ) or 0

    return StatsOut(
        total_contacts=total,
        unique_emails=unique_emails,
        unique_phones=unique_phones,
        contacts_with_email=with_email,
        contacts_with_phone=with_phone,
        contacts_with_both=with_both,
        last_24h_contacts=last_24h,
        last_contact_at=last_contact_at,
        active_services=active_services,
        available_services=max(0, active_services - exhausted_services),
        total_services=total_services,
        exhausted_services=exhausted_services,
        by_origin=by_origin,
        by_extractor=by_extractor,
        suppressed_contacts=db.scalar(select(func.count(Contact.id)).where(Contact.suppressed_at.is_not(None))) or 0,
        optout_entries=odb.scalar(select(func.count(ExcludedContact.id))) or 0,
        by_country=by_country,
        by_sector=by_sector,
        classified_contacts=classified,
        classification_pending=pending,
    )
