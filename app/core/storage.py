"""Guardado en la base de datos común con deduplicación estricta y filtro de cumplimiento.

Antes de deduplicar, cada contacto pasa por el filtro del módulo CRM (`app.crm.guard`): si su
correo o teléfono está en la lista de exclusión, o su correo pertenece a una empresa que se dio
de baja por NIT, NO se guarda y se cuenta en `suppressed`. Si la lista no responde se lanza
`SuppressionUnavailable` (falla cerrada) y no se guarda nada.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Iterable

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.classify import Classification, classify_contact
from app.core.normalizer import NormalizedContact
from app.crm.guard import filter_contacts
from app.database import SessionLocal
from app.models import Contact

# Serializa la verificación + inserción (webhook y motor interno escriben en paralelo)
_WRITE_LOCK = threading.Lock()


@dataclass
class SaveResult:
    saved: int = 0
    ignored_duplicates: int = 0
    # Bloqueados por la lista de exclusión (no se guardan)
    suppressed: int = 0
    suppressed_by_reason: dict[str, int] = field(default_factory=dict)

    def __iadd__(self, other: "SaveResult") -> "SaveResult":
        self.saved += other.saved
        self.ignored_duplicates += other.ignored_duplicates
        self.suppressed += other.suppressed
        for reason, count in other.suppressed_by_reason.items():
            self.suppressed_by_reason[reason] = self.suppressed_by_reason.get(reason, 0) + count
        return self


def _exists(db: Session, contact: NormalizedContact) -> bool:
    """Regla de duplicado:
    - email + phone -> existe la misma combinación (email, phone)
    - solo email    -> el email ya existe en cualquier registro
    - solo phone    -> el teléfono ya existe en cualquier registro
    """
    stmt = select(Contact.id)
    if contact.email and contact.phone:
        stmt = stmt.where(Contact.email == contact.email, Contact.phone == contact.phone)
    elif contact.email:
        stmt = stmt.where(Contact.email == contact.email)
    else:
        stmt = stmt.where(Contact.phone == contact.phone)
    return db.execute(stmt.limit(1)).first() is not None


def save_contacts(
    contacts: Iterable[NormalizedContact],
    *,
    service_origin: str,
    batch_id: str | None = None,
    default_source_url: str | None = None,
    extracted_by: str | None = None,
    dry_run: bool = False,
    db: Session | None = None,
    hint: Classification | None = None,
) -> SaveResult:
    """Guarda contactos nuevos. Cada uno se clasifica por país y sector (`app.core.classify`):
    con el perfil Parze del lote si lo trae, o deducido de la URL, el correo, el teléfono y
    `hint` (pista de la página que calcula el motor de scraping)."""
    result = SaveResult()
    items = list(contacts)
    if not items:
        return result

    # Cumplimiento: lista de exclusión (correo, teléfono y dominio de empresas dadas de baja por NIT)
    guard = filter_contacts(items)
    if guard.blocked:
        result.suppressed = len(guard.blocked)
        result.suppressed_by_reason = guard.by_reason
        items = guard.allowed
        if not items:
            return result

    own_session = db is None
    session = db or SessionLocal()
    try:
        with _WRITE_LOCK:
            seen: set[tuple[str, str]] = set()
            seen_emails: set[str] = set()
            seen_phones: set[str] = set()
            pending: list[Contact] = []
            for contact in items:
                key = contact.key
                duplicated_in_batch = key in seen or (
                    (contact.email and not contact.phone and contact.email in seen_emails)
                    or (contact.phone and not contact.email and contact.phone in seen_phones)
                )
                if duplicated_in_batch or _exists(session, contact):
                    result.ignored_duplicates += 1
                    continue
                seen.add(key)
                if contact.email:
                    seen_emails.add(contact.email)
                if contact.phone:
                    seen_phones.add(contact.phone)
                result.saved += 1
                if dry_run:
                    continue
                source_url = contact.source_url or default_source_url
                profile = classify_contact(
                    email=contact.email, phone=contact.phone, source_url=source_url, batch_id=batch_id, hint=hint
                )
                row = Contact(
                    email=contact.email,
                    phone=contact.phone,
                    source_url=source_url,
                    service_origin=service_origin,
                    batch_id=batch_id,
                    extracted_by=extracted_by,
                    country=profile.country,
                    sector=profile.sector,
                    prospect_level=profile.level,
                    class_source=profile.source,
                )
                session.add(row)
                pending.append(row)
                session.flush()

            if dry_run:
                session.rollback()
                return result
            try:
                session.commit()
            except IntegrityError:
                # Red de seguridad: reintenta fila por fila respetando el índice único
                session.rollback()
                result = SaveResult(suppressed=result.suppressed, suppressed_by_reason=result.suppressed_by_reason)
                for row in pending:
                    try:
                        with session.begin_nested():
                            session.add(
                                Contact(
                                    email=row.email,
                                    phone=row.phone,
                                    source_url=row.source_url,
                                    service_origin=row.service_origin,
                                    batch_id=row.batch_id,
                                    extracted_by=row.extracted_by,
                                    country=row.country,
                                    sector=row.sector,
                                    prospect_level=row.prospect_level,
                                    class_source=row.class_source,
                                )
                            )
                        result.saved += 1
                    except IntegrityError:
                        result.ignored_duplicates += 1
                result.ignored_duplicates += len(items) - len(pending)
                session.commit()
    finally:
        if own_session:
            session.close()
    return result
