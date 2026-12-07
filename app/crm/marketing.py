"""Elegibilidad publicitaria (servicio `marketing.ts` del antiguo CRM).

`get_marketing_eligibility(email)` solo devuelve `allowed = True` si:
1. el correo es válido;
2. ni el correo, ni el NIT de su empresa, ni el dominio de una empresa dada de baja por NIT
   están en la lista de exclusión (la lista manda aunque el contacto no exista);
3. existe en company_contacts;
4. su marketing_status es 'active'.

Motivos (`reason`): OK · INVALID_EMAIL · EMAIL_SUPPRESSED · NIT_SUPPRESSED ·
COMPANY_DOMAIN_SUPPRESSED · CONTACT_NOT_FOUND · CONTACT_NOT_ACTIVE

Uso antes de cualquier envío futuro:

    from app.crm.marketing import can_send_marketing_email, filter_sendable_emails
    if not can_send_marketing_email(destinatario):
        return
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.constants import MarketingStatus
from app.core.normalizer import normalize_email
from app.crm.suppression import company_domains, domain_match, email_domain
from app.models import CompanyContact
from app.models_optout import ExcludedContact

EligibilityReason = Literal[
    "OK",
    "INVALID_EMAIL",
    "CONTACT_NOT_FOUND",
    "CONTACT_NOT_ACTIVE",
    "EMAIL_SUPPRESSED",
    "NIT_SUPPRESSED",
    "COMPANY_DOMAIN_SUPPRESSED",
]

_CHUNK = 500


@dataclass
class MarketingEligibility:
    allowed: bool
    reason: EligibilityReason
    email: str | None
    contact_id: uuid.UUID | None = None
    marketing_status: MarketingStatus | None = None
    suppressed_at: datetime | None = None
    matched_domain: str | None = None


def get_marketing_eligibility(raw_email: str, db: Session, odb: Session) -> MarketingEligibility:
    email = normalize_email(raw_email)
    if email is None:
        return MarketingEligibility(False, "INVALID_EMAIL", None)

    contacts = db.scalars(
        select(CompanyContact).where(CompanyContact.corporate_email == email).order_by(CompanyContact.created_at)
    ).all()
    nits = sorted({c.nit for c in contacts if c.nit})
    first = contacts[0] if contacts else None

    conditions = [ExcludedContact.email == email]
    if nits:
        conditions.append(ExcludedContact.nit.in_(nits))
    suppression = odb.scalars(
        select(ExcludedContact).where(or_(*conditions)).order_by(ExcludedContact.declined_at).limit(1)
    ).first()
    if suppression is not None:
        return MarketingEligibility(
            False,
            "EMAIL_SUPPRESSED" if suppression.email == email else "NIT_SUPPRESSED",
            email,
            first.id if first else None,
            first.marketing_status if first else None,
            suppression.declined_at,
        )
    domain = domain_match(email_domain(email), company_domains(odb, db))
    if domain:
        return MarketingEligibility(
            False,
            "COMPANY_DOMAIN_SUPPRESSED",
            email,
            first.id if first else None,
            first.marketing_status if first else None,
            matched_domain=domain,
        )
    if first is None:
        return MarketingEligibility(False, "CONTACT_NOT_FOUND", email)
    active = next((c for c in contacts if c.marketing_status == MarketingStatus.ACTIVE), None)
    if active is None:
        return MarketingEligibility(False, "CONTACT_NOT_ACTIVE", email, first.id, first.marketing_status)
    return MarketingEligibility(True, "OK", email, active.id, active.marketing_status)


def can_send_marketing_email(email: str, db: Session | None = None, odb: Session | None = None) -> bool:
    """Atajo booleano (`if not can_send_marketing_email(to): return`)."""
    if db is not None and odb is not None:
        return get_marketing_eligibility(email, db, odb).allowed
    from app.database import SessionLocal, optout_session

    with SessionLocal() as own_db, optout_session() as own_odb:
        return get_marketing_eligibility(email, own_db, own_odb).allowed


@dataclass
class SendableFilter:
    sendable: list[str] = field(default_factory=list)
    blocked: list[dict[str, str]] = field(default_factory=list)
    invalid: list[str] = field(default_factory=list)


def filter_sendable_emails(emails: Iterable[str], db: Session, odb: Session) -> SendableFilter:
    """Versión por lotes: conserva el orden, quita repetidos y explica cada bloqueo."""
    result = SendableFilter()
    ordered: list[str] = []
    seen: set[str] = set()
    for raw in emails:
        email = normalize_email(raw)
        if email is None:
            result.invalid.append(str(raw))
        elif email not in seen:
            seen.add(email)
            ordered.append(email)
    if not ordered:
        return result

    contacts: dict[str, list[CompanyContact]] = {}
    for start in range(0, len(ordered), _CHUNK):
        for contact in db.scalars(
            select(CompanyContact).where(CompanyContact.corporate_email.in_(ordered[start : start + _CHUNK]))
        ):
            contacts.setdefault(contact.corporate_email or "", []).append(contact)
    nits = sorted({c.nit for group in contacts.values() for c in group if c.nit})

    blocked_emails: set[str] = set()
    blocked_nits: set[str] = set()
    for start in range(0, len(ordered), _CHUNK):
        blocked_emails.update(
            odb.scalars(select(ExcludedContact.email).where(ExcludedContact.email.in_(ordered[start : start + _CHUNK])))
        )
    for start in range(0, len(nits), _CHUNK):
        blocked_nits.update(
            n for n in odb.scalars(select(ExcludedContact.nit).where(ExcludedContact.nit.in_(nits[start : start + _CHUNK]))) if n
        )
    domains = company_domains(odb, db)

    for email in ordered:
        group = contacts.get(email, [])
        reason: str | None = None
        if email in blocked_emails:
            reason = "EMAIL_SUPPRESSED"
        elif any(c.nit and c.nit in blocked_nits for c in group):
            reason = "NIT_SUPPRESSED"
        elif domain_match(email_domain(email), domains):
            reason = "COMPANY_DOMAIN_SUPPRESSED"
        elif not group:
            reason = "CONTACT_NOT_FOUND"
        elif not any(c.marketing_status == MarketingStatus.ACTIVE for c in group):
            reason = "CONTACT_NOT_ACTIVE"
        if reason is None:
            result.sendable.append(email)
        else:
            result.blocked.append({"email": email, "reason": reason})
    return result
