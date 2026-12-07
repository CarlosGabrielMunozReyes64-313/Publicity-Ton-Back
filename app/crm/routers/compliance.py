"""Elegibilidad, cumplimiento, auditoría y resumen del módulo CRM."""

from __future__ import annotations

import csv
import io
import math
import uuid
from collections.abc import Iterator
from datetime import datetime, timezone
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, status
from fastapi.responses import StreamingResponse
from sqlalchemy import Select, func, or_, select
from sqlalchemy.orm import Session

from app.config import settings
from app.constants import MarketingStatus
from app.core.errors import api_error
from app.core.normalizer import normalize_contact
from app.core.optout import resync_marketing_status
from app.crm import CRM_LEGACY_PREFIXES, CRM_PREFIX, audit
from app.crm.audit import ACTOR_TYPES, Actor
from app.crm.compat import CRM_SOURCE_BY_OPTOUT, crm_eligibility, crm_status
from app.crm.flags import count_suppressed, purge_suppressed, resync_flags
from app.crm.guard import SuppressionUnavailable, filter_contacts
from app.crm.marketing import filter_sendable_emails, get_marketing_eligibility
from app.crm.schemas import EmailsIn
from app.crm.suppression import company_domains, full_index, invalidate_cache
from app.database import SessionLocal, get_db, get_optout_db, triggers_link_blocks
from app.models import AppUser, AuditEvent, CompanyContact, Contact
from app.models_optout import ExcludedContact
from app.schemas.webhook import IngestPayload
from app.security import Principal, require_approved_admin, require_user_or_webhook_key, require_viewer

info_router = APIRouter(tags=["CRM"])
router = APIRouter(prefix=CRM_PREFIX, tags=["CRM · cumplimiento y auditoría"])


# --------------------------------------------------------------------------- #
# Información del módulo
# --------------------------------------------------------------------------- #
@info_router.get(CRM_PREFIX, summary="Módulo CRM integrado: rutas y configuración pública")
def crm_info() -> dict:
    return {
        "module": "crm",
        "integrated": True,
        "version": settings.version,
        "prefix": CRM_PREFIX,
        "legacy_prefixes": list(CRM_LEGACY_PREFIXES),
        "enforcement": {
            "ingest": settings.optout_enforce_on_ingest,
            "company_domains": settings.optout_block_company_domains,
        },
        "signed_webhook_enabled": bool(settings.suppression_webhook_secret),
        "public_unsubscribe_enabled": settings.optout_public_unsubscribe_enabled,
        "unsubscribe_token_ttl_days": settings.unsubscribe_token_ttl_days or None,
        "endpoints": {
            "auth": f"{CRM_PREFIX}/auth/login",
            "admin_users": f"{CRM_PREFIX}/admin/users",
            "suppressions": f"{CRM_PREFIX}/suppressions",
            "decline": f"{CRM_PREFIX}/suppressions/decline",
            "eligibility": f"{CRM_PREFIX}/eligibility?email=",
            "check_contacts": f"{CRM_PREFIX}/compliance/check-contacts",
            "audit": f"{CRM_PREFIX}/audit",
            "summary": f"{CRM_PREFIX}/summary",
        },
    }


# --------------------------------------------------------------------------- #
# Resumen
# --------------------------------------------------------------------------- #
@router.get("/summary", summary="Resumen del CRM: bajas, contactos empresariales, usuarios y datos recolectados")
def summary(
    _user: AppUser = Depends(require_viewer),
    db: Session = Depends(get_db),
    odb: Session = Depends(get_optout_db),
) -> dict:
    by_source = {name: 0 for name in CRM_SOURCE_BY_OPTOUT.values()}
    for source, count in odb.execute(
        select(ExcludedContact.source, func.count(ExcludedContact.id)).group_by(ExcludedContact.source)
    ).all():
        by_source[CRM_SOURCE_BY_OPTOUT[source]] = count
    by_reason: dict[str, int] = {}
    for reason, count in odb.execute(
        select(ExcludedContact.decline_reason, func.count(ExcludedContact.id)).group_by(ExcludedContact.decline_reason)
    ).all():
        by_reason[reason or "SIN_MOTIVO"] = count
    with_nit = odb.scalar(select(func.count(ExcludedContact.id)).where(ExcludedContact.nit.is_not(None))) or 0
    with_phone = odb.scalar(select(func.count(ExcludedContact.id)).where(ExcludedContact.phone.is_not(None))) or 0

    by_status = {crm_status(s): 0 for s in MarketingStatus}
    for status_value, count in db.execute(
        select(CompanyContact.marketing_status, func.count(CompanyContact.id)).group_by(CompanyContact.marketing_status)
    ).all():
        by_status[crm_status(status_value)] = count
    by_lead_source = {
        source: count
        for source, count in db.execute(
            select(CompanyContact.lead_source, func.count(CompanyContact.id)).group_by(CompanyContact.lead_source)
        ).all()
    }
    active_with_email = db.execute(
        select(CompanyContact.corporate_email, CompanyContact.nit).where(
            CompanyContact.marketing_status == MarketingStatus.ACTIVE, CompanyContact.corporate_email.is_not(None)
        )
    ).all()
    eligible = 0
    if active_with_email:
        emails = sorted({row.corporate_email for row in active_with_email})
        nits = sorted({row.nit for row in active_with_email if row.nit})
        blocked_emails: set[str] = set()
        blocked_nits: set[str] = set()
        for start in range(0, len(emails), 500):
            blocked_emails.update(
                odb.scalars(select(ExcludedContact.email).where(ExcludedContact.email.in_(emails[start : start + 500])))
            )
        for start in range(0, len(nits), 500):
            blocked_nits.update(
                n for n in odb.scalars(select(ExcludedContact.nit).where(ExcludedContact.nit.in_(nits[start : start + 500]))) if n
            )
        eligible = sum(
            1 for row in active_with_email
            if row.corporate_email not in blocked_emails and not (row.nit and row.nit in blocked_nits)
        )

    users = {
        "pending": db.scalar(select(func.count(AppUser.id)).where(AppUser.is_approved.is_(False))) or 0,
        "active": db.scalar(
            select(func.count(AppUser.id)).where(AppUser.is_approved.is_(True), AppUser.is_active.is_(True))
        ) or 0,
        "revoked": db.scalar(select(func.count(AppUser.id)).where(AppUser.is_active.is_(False))) or 0,
    }
    return {
        "suppressions": {
            "total": sum(by_source.values()),
            "by_source": by_source,
            "by_reason": by_reason,
            "with_nit": with_nit,
            "with_phone": with_phone,
            "blocked_company_domains": len(company_domains(odb, db)),
        },
        "company_contacts": {
            "total": sum(by_status.values()),
            "by_marketing_status": by_status,
            "by_lead_source": by_lead_source,
            "marketing_eligible": eligible,
        },
        "scraped_contacts": {
            "total": db.scalar(select(func.count(Contact.id))) or 0,
            "suppressed": count_suppressed(db),
        },
        "users": users,
        "enforcement": {
            "ingest": settings.optout_enforce_on_ingest,
            "company_domains": settings.optout_block_company_domains,
            "db_triggers": triggers_link_blocks(),
        },
    }


# --------------------------------------------------------------------------- #
# Elegibilidad publicitaria
# --------------------------------------------------------------------------- #
@router.get("/eligibility", summary="getMarketingEligibility: ¿se le puede enviar publicidad? (usuario o X-API-Key)")
def eligibility(
    email: str = Query(..., max_length=254),
    _principal: Principal = Depends(require_user_or_webhook_key),
    db: Session = Depends(get_db),
    odb: Session = Depends(get_optout_db),
) -> dict:
    return crm_eligibility(get_marketing_eligibility(email, db, odb))


@router.post("/eligibility/filter", summary="filterSendableEmails: separa una lista antes de una campaña")
def eligibility_filter(
    payload: EmailsIn,
    _principal: Principal = Depends(require_user_or_webhook_key),
    db: Session = Depends(get_db),
    odb: Session = Depends(get_optout_db),
) -> dict:
    result = filter_sendable_emails(payload.emails, db, odb)
    return {"sendable": result.sendable, "blocked": result.blocked, "invalid": result.invalid}


# --------------------------------------------------------------------------- #
# Cumplimiento
# --------------------------------------------------------------------------- #
@router.post(
    "/compliance/check-contacts",
    summary="Consulta previa para agentes (n8n, Dify, Make…): ¿qué contactos aceptaría la ingesta?",
)
def check_contacts(
    payload: IngestPayload,
    _principal: Principal = Depends(require_user_or_webhook_key),
) -> dict:
    """Mismo formato flexible que POST /api/webhook/ingest. No guarda nada."""
    results: list[dict[str, Any]] = []
    candidates = []
    for item in payload.contacts:
        raw = item.model_dump()
        email = raw.get("email")
        phone = raw.get("phone")
        contact = normalize_contact(
            email[0] if isinstance(email, list) and email else email,
            phone[0] if isinstance(phone, list) and phone else phone,
        )
        if contact is None:
            results.append({"email": email, "phone": phone, "allowed": False, "reason": "INVALID", "matched": None})
            continue
        candidates.append((len(results), contact))
        results.append({"email": contact.email, "phone": contact.phone, "allowed": True, "reason": "OK", "matched": None})
    try:
        guard = filter_contacts([contact for _, contact in candidates])
    except SuppressionUnavailable as exc:
        raise api_error(503, "SERVICE_UNAVAILABLE", "La lista de exclusión no está disponible") from exc
    blocked = {id(contact): hit for contact, hit in guard.blocked}
    for position, contact in candidates:
        hit = blocked.get(id(contact))
        if hit is not None:
            results[position].update(allowed=False, reason=f"SUPPRESSED_{hit.reason.upper()}", matched=hit.value)
    return {
        "received": len(results),
        "allowed": sum(1 for r in results if r["allowed"]),
        "blocked": sum(1 for r in results if not r["allowed"] and r["reason"] != "INVALID"),
        "invalid": sum(1 for r in results if r["reason"] == "INVALID"),
        "enforced": settings.optout_enforce_on_ingest,
        "results": results,
    }


@router.post("/compliance/resync", summary="Re-aplicar la lista a contactos empresariales y recolectados (ADMIN)")
def compliance_resync(
    admin: AppUser = Depends(require_approved_admin),
    db: Session = Depends(get_db),
    odb: Session = Depends(get_optout_db),
) -> dict:
    marked = resync_marketing_status(db, odb)
    invalidate_cache()
    flagged, cleared = resync_flags(db, full_index(odb, db))
    audit.record_now(
        "suppression.resync",
        actor=Actor.user(admin),
        summary=f"Re-sincronización: {marked} contacto(s) empresariales y {flagged} recolectado(s) marcados",
        details={"company_contacts_marked": marked, "scraped_flagged": flagged, "scraped_cleared": cleared},
    )
    return {
        "company_contacts_marked": marked,
        "scraped_contacts_flagged": flagged,
        "scraped_contacts_cleared": cleared,
        "mode": "database_triggers" if triggers_link_blocks() else "application",
    }


@router.post(
    "/compliance/purge-suppressed",
    summary="Borrar definitivamente los contactos recolectados que están en la lista de exclusión (ADMIN)",
)
def compliance_purge(
    dry_run: bool = Query(True, description="true: solo cuenta (por defecto) · false: borra"),
    admin: AppUser = Depends(require_approved_admin),
    db: Session = Depends(get_db),
) -> dict:
    count = purge_suppressed(db, dry_run=dry_run)
    if not dry_run and count:
        audit.record_now(
            "contacts.purge_suppressed",
            actor=Actor.user(admin),
            entity_type="contacts",
            summary=f"{count} contacto(s) recolectado(s) excluidos eliminados",
            details={"deleted": count},
        )
    return {"dry_run": dry_run, "suppressed_contacts": count, "deleted": 0 if dry_run else count}


# --------------------------------------------------------------------------- #
# Auditoría
# --------------------------------------------------------------------------- #
def _audit_query(
    action: str | None,
    actor: str | None,
    actor_type: str | None,
    entity_type: str | None,
    entity_id: str | None,
    since: datetime | None,
    until: datetime | None,
) -> Select:
    stmt = select(AuditEvent)
    if action:
        stmt = stmt.where(
            AuditEvent.action.like(f"{action[:-1]}%") if action.endswith("*") else AuditEvent.action == action
        )
    if actor:
        term = actor.strip()
        conditions = [func.lower(AuditEvent.actor_label).like(f"%{term.lower()}%")]
        try:
            conditions.append(AuditEvent.actor_id == uuid.UUID(term))
        except ValueError:
            pass
        stmt = stmt.where(or_(*conditions))
    if actor_type:
        stmt = stmt.where(AuditEvent.actor_type == actor_type)
    if entity_type:
        stmt = stmt.where(AuditEvent.entity_type == entity_type)
    if entity_id:
        stmt = stmt.where(AuditEvent.entity_id == entity_id)
    if since:
        stmt = stmt.where(AuditEvent.occurred_at >= since)
    if until:
        stmt = stmt.where(AuditEvent.occurred_at <= until)
    return stmt


def _event(row: AuditEvent) -> dict[str, Any]:
    return {
        "id": row.id,
        "occurred_at": row.occurred_at,
        "actor_type": row.actor_type,
        "actor_id": row.actor_id,
        "actor_label": row.actor_label,
        "action": row.action,
        "entity_type": row.entity_type,
        "entity_id": row.entity_id,
        "summary": row.summary,
        "details": row.details,
        "ip_address": row.ip_address,
        "user_agent": row.user_agent,
        "request_id": row.request_id,
    }


ActorType = Literal["user", "admin_key", "webhook_key", "signed_webhook", "unsubscribe_link", "system", "cli"]
assert set(ActorType.__args__) == set(ACTOR_TYPES)  # type: ignore[attr-defined]


@router.get("/audit", summary="Bitácora de auditoría (solo ADMIN)")
def list_audit(
    action: str | None = Query(None, max_length=60, description="Exacta (user.approve) o prefijo con * (user.*)"),
    actor: str | None = Query(None, max_length=254, description="Correo/etiqueta (contiene) o id del usuario"),
    actor_type: ActorType | None = Query(None),
    entity_type: str | None = Query(None, max_length=40),
    entity_id: str | None = Query(None, max_length=64),
    since: datetime | None = Query(None),
    until: datetime | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=500),
    _admin: AppUser = Depends(require_approved_admin),
    db: Session = Depends(get_db),
) -> dict:
    stmt = _audit_query(action, actor, actor_type, entity_type, entity_id, since, until)
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = db.scalars(
        stmt.order_by(AuditEvent.occurred_at.desc(), AuditEvent.id.desc()).offset((page - 1) * page_size).limit(page_size)
    ).all()
    return {
        "items": [_event(row) for row in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": max(1, math.ceil(total / page_size)),
    }


@router.get("/audit/export", summary="Exportar la bitácora en CSV (solo ADMIN)")
def export_audit(
    action: str | None = Query(None, max_length=60),
    actor: str | None = Query(None, max_length=254),
    actor_type: ActorType | None = Query(None),
    entity_type: str | None = Query(None, max_length=40),
    entity_id: str | None = Query(None, max_length=64),
    since: datetime | None = Query(None),
    until: datetime | None = Query(None),
    _admin: AppUser = Depends(require_approved_admin),
) -> StreamingResponse:
    stmt = _audit_query(action, actor, actor_type, entity_type, entity_id, since, until).order_by(
        AuditEvent.occurred_at.desc(), AuditEvent.id.desc()
    )
    fields = ["id", "occurred_at", "actor_type", "actor_id", "actor_label", "action", "entity_type", "entity_id",
              "summary", "ip_address", "user_agent", "request_id", "details"]

    def rows() -> Iterator[str]:
        import json

        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=fields)
        buffer.write("﻿")
        writer.writeheader()
        with SessionLocal() as db:
            for count, row in enumerate(db.scalars(stmt.execution_options(yield_per=1000)), start=1):
                data = _event(row)
                data["occurred_at"] = row.occurred_at.isoformat().replace("+00:00", "Z")
                data["details"] = json.dumps(row.details, ensure_ascii=False) if row.details else ""
                writer.writerow(data)
                if count % 500 == 0:
                    yield buffer.getvalue()
                    buffer.seek(0)
                    buffer.truncate(0)
        yield buffer.getvalue()

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    return StreamingResponse(
        rows(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="audit_{stamp}.csv"'},
        status_code=status.HTTP_200_OK,
    )
