"""Importa los datos de una base del antiguo microservicio CRM (Node/Prisma) al backend unificado.

    python -m app.cli crm-import --from-url postgresql://usuario:clave@host:5432/publicity_crm [--dry-run]

Correspondencia (se conservan los UUID, los hashes Argon2id y las fechas originales):

    CRM app_users              → app_users           (role ADMIN/OPERATOR/VIEWER → admin/operator/viewer)
    CRM company_contacts       → company_contacts    (contact_person_name → contact_name,
                                                      contact_person_role → role_title,
                                                      industry_sector → industry, website_url → website,
                                                      NIT 900123456-8 → nit 900123456 + nit_dv 8,
                                                      país "Colombia" → "CO", marketing_status en minúsculas)
    CRM unsubscribed_contacts  → optout.excluded_contacts
                                                     (decline_source MANUAL_ADMIN → manual,
                                                      EXTERNAL_IMPORT → import, FUTURE_EMAIL_LINK →
                                                      future_email_unsubscribe, API_WEBHOOK → webhook;
                                                      campaign_reference → campaign_ref)

Lo que ya exista en el destino (mismo correo, NIT o id) se omite: el comando se puede repetir.
Las contraseñas siguen funcionando (argon2-cffi verifica los hashes de @node-rs/argon2 y los
actualiza a sus parámetros en el siguiente login).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import timezone
from typing import Any

from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from app.config import normalize_database_url, safe_database_url
from app.constants import MarketingStatus, OptoutSource, UserRole
from app.core.logbus import get_logger
from app.core.nit import NitError, nit_base, normalize_nit

log = get_logger("crm")

COUNTRY_CODES = {
    "colombia": "CO", "co": "CO", "méxico": "MX", "mexico": "MX", "perú": "PE", "peru": "PE", "chile": "CL",
    "ecuador": "EC", "españa": "ES", "espana": "ES", "spain": "ES", "estados unidos": "US", "usa": "US",
    "united states": "US", "venezuela": "VE", "panamá": "PA", "panama": "PA", "argentina": "AR",
    "brasil": "BR", "brazil": "BR", "costa rica": "CR", "guatemala": "GT", "uruguay": "UY", "paraguay": "PY",
    "bolivia": "BO", "república dominicana": "DO", "republica dominicana": "DO",
}
SOURCE_MAP = {
    "MANUAL_ADMIN": OptoutSource.MANUAL,
    "EXTERNAL_IMPORT": OptoutSource.IMPORT,
    "FUTURE_EMAIL_LINK": OptoutSource.FUTURE_EMAIL_UNSUBSCRIBE,
    "API_WEBHOOK": OptoutSource.WEBHOOK,
}


@dataclass
class TableReport:
    read: int = 0
    imported: int = 0
    skipped: int = 0
    problems: list[str] = field(default_factory=list)


@dataclass
class CrmImportReport:
    source: str
    dry_run: bool
    users: TableReport = field(default_factory=TableReport)
    company_contacts: TableReport = field(default_factory=TableReport)
    suppressions: TableReport = field(default_factory=TableReport)


def _utc(value: Any) -> Any:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _country(raw: str | None) -> tuple[str, str | None]:
    value = (raw or "").strip()
    if not value:
        return "CO", None
    if len(value) == 2 and value.isalpha():
        return value.upper(), None
    code = COUNTRY_CODES.get(value.lower())
    return (code, None) if code else ("CO", value)


def _rows(source: Session, sql: str) -> list[Any]:
    return list(source.execute(text(sql)).mappings())


def import_from_crm(source_url: str, *, dry_run: bool = False) -> CrmImportReport:
    from app.core.accounts import enable_maintenance
    from app.crm.audit import Actor, add_event
    from app.database import SessionLocal, optout_session
    from app.models import AppUser, CompanyContact
    from app.models_optout import ExcludedContact

    url = normalize_database_url(source_url)
    report = CrmImportReport(source=safe_database_url(url), dry_run=dry_run)
    source_engine = create_engine(url, pool_pre_ping=True)
    with Session(source_engine) as source, SessionLocal() as db, optout_session() as odb:
        tables = set(source.execute(text(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
        )).scalars())
        missing = {"app_users", "company_contacts", "unsubscribed_contacts"} - tables
        if missing:
            raise RuntimeError(f"La base de origen no parece del CRM: faltan las tablas {', '.join(sorted(missing))}")

        enable_maintenance(db)

        # ------------------------------------------------------------- usuarios
        users = _rows(source, "SELECT * FROM app_users ORDER BY created_at, id")
        report.users.read = len(users)
        existing_emails = {e for e in db.scalars(select(AppUser.email))}
        existing_ids = {i for i in db.scalars(select(AppUser.id))}
        imported_users: list[tuple[AppUser, Any]] = []
        for row in users:
            email = (row["email"] or "").strip().lower()
            user_id = uuid.UUID(str(row["id"]))
            if email in existing_emails or user_id in existing_ids:
                report.users.skipped += 1
                continue
            try:
                role = UserRole(str(row["role"]).lower())
            except ValueError:
                report.users.problems.append(f"{email}: rol desconocido {row['role']!r} → viewer")
                role = UserRole.VIEWER
            user = AppUser(
                id=user_id,
                full_name=row["full_name"],
                email=email,
                password_hash=row["password_hash"],
                role=role,
                is_approved=bool(row["is_approved"]),
                is_active=bool(row["is_active"]),
                approved_by=None,  # se restaura en la segunda pasada (el aprobador puede venir después)
                approved_at=_utc(row["approved_at"]) if row["is_approved"] else None,
                last_login_at=_utc(row["last_login_at"]),
                created_at=_utc(row["created_at"]),
                updated_at=_utc(row["updated_at"]),
            )
            db.add(user)
            imported_users.append((user, row["approved_by"]))
            existing_emails.add(email)
            existing_ids.add(user_id)
        db.flush()
        known_ids = existing_ids
        for user, approver in imported_users:
            if approver is not None and uuid.UUID(str(approver)) in known_ids and user.is_approved:
                user.approved_by = uuid.UUID(str(approver))
        db.flush()
        report.users.imported = len(imported_users)

        # --------------------------------------------------- contactos empresariales
        contacts = _rows(source, "SELECT * FROM company_contacts ORDER BY created_at, id")
        report.company_contacts.read = len(contacts)
        taken_emails = {e for e in db.scalars(select(CompanyContact.corporate_email)) if e}
        taken_nits = {n for n in db.scalars(select(CompanyContact.nit)) if n}
        taken_ids = {i for i in db.scalars(select(CompanyContact.id))}
        for row in contacts:
            email = (row["corporate_email"] or "").strip().lower() or None
            contact_id = uuid.UUID(str(row["id"]))
            country, unknown_country = _country(row["country"])
            try:
                base, dv = normalize_nit(row["nit"], country) if row["nit"] else (None, None)
            except NitError as exc:
                report.company_contacts.problems.append(f"{row['company_name']}: {exc}")
                report.company_contacts.skipped += 1
                continue
            if contact_id in taken_ids or (email and email in taken_emails) or (base and base in taken_nits):
                report.company_contacts.skipped += 1
                continue
            notes = row["notes"]
            if unknown_country:
                notes = ((notes + "\n") if notes else "") + f"País original en el CRM: {unknown_country}"
            status_value = str(row["marketing_status"]).lower()
            created_by = uuid.UUID(str(row["created_by"])) if row["created_by"] else None
            db.add(
                CompanyContact(
                    id=contact_id,
                    company_name=row["company_name"],
                    nit=base,
                    nit_dv=dv,
                    corporate_email=email,
                    phone_number=row["phone_number"],
                    secondary_phone=row["secondary_phone"],
                    contact_name=row["contact_person_name"],
                    role_title=row["contact_person_role"],
                    industry=row["industry_sector"],
                    city=row["city"],
                    country=country,
                    website=row["website_url"],
                    notes=notes,
                    marketing_status=MarketingStatus(status_value)
                    if status_value in {m.value for m in MarketingStatus}
                    else MarketingStatus.ACTIVE,
                    lead_source=(row["lead_source"] or "MANUAL").upper(),
                    tags=sorted({str(t).strip().lower() for t in (row["tags"] or []) if str(t).strip()}),
                    created_by=created_by if created_by in known_ids else None,
                    updated_by=None,
                    created_at=_utc(row["created_at"]),
                    updated_at=_utc(row["updated_at"]),
                )
            )
            taken_ids.add(contact_id)
            if email:
                taken_emails.add(email)
            if base:
                taken_nits.add(base)
            report.company_contacts.imported += 1
        db.flush()

        # ------------------------------------------------------------- bajas
        suppressions = _rows(source, "SELECT * FROM unsubscribed_contacts ORDER BY declined_at, id")
        report.suppressions.read = len(suppressions)
        taken = {e for e in odb.scalars(select(ExcludedContact.email))}
        for row in suppressions:
            email = (row["email"] or "").strip().lower()
            if email in taken:
                report.suppressions.skipped += 1
                continue
            odb.add(
                ExcludedContact(
                    id=uuid.UUID(str(row["id"])),
                    email=email,
                    nit=nit_base(row["nit"]),
                    reason=None,
                    source=SOURCE_MAP.get(str(row["decline_source"]), OptoutSource.MANUAL),
                    campaign_ref=(row["campaign_reference"] or None) and row["campaign_reference"][:120],
                    declined_at=_utc(row["declined_at"]),
                    notes="Importado del CRM (unsubscribed_contacts)",
                    decline_reason=row["decline_reason"],
                    contact_id=uuid.UUID(str(row["contact_id"])) if row["contact_id"] else None,
                    ip_address=row["ip_address"],
                    user_agent=row["user_agent"],
                )
            )
            taken.add(email)
            report.suppressions.imported += 1

        if dry_run:
            odb.rollback()
            db.rollback()
            return report

        add_event(
            db,
            "crm.import",
            actor=Actor.cli("crm-import"),
            summary=(
                f"Importación del CRM: {report.users.imported} usuarios, {report.company_contacts.imported} "
                f"contactos, {report.suppressions.imported} bajas"
            ),
            details={
                "source": report.source,
                "users": vars(report.users),
                "company_contacts": vars(report.company_contacts),
                "suppressions": vars(report.suppressions),
            },
        )
        db.commit()
        odb.commit()

        # Re-aplica la lista a los contactos (los triggers ya lo hacen con ambos bloques en la misma base)
        from app.core.optout import resync_marketing_status
        from app.crm.flags import resync_flags
        from app.crm.suppression import full_index, invalidate_cache

        resync_marketing_status(db, odb)
        invalidate_cache()
        resync_flags(db, full_index(odb, db))
    log.info(
        "Importación del CRM desde %s: %d usuarios, %d contactos empresariales, %d bajas",
        report.source, report.users.imported, report.company_contacts.imported, report.suppressions.imported,
    )
    return report
