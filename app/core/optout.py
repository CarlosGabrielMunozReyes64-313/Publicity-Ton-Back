"""Lista global de exclusión publicitaria (bloque 2): consulta, registro y propagación.

Funciones principales
---------------------
- `is_email_excluded(email)`  → bool. Úsala SIEMPRE antes de enviar un correo publicitario.
- `register_exclusion(...)`   → registra una baja (idempotente) y marca los contactos.
- `import_exclusions(...)`    → carga masiva (CSV/JSON).
- `check_emails(...)`         → separa una lista en enviables / excluidos / inválidos.
- `marketing_eligibility(...)`→ ¿se le puede escribir a este contacto empresarial?
- `resync_marketing_status()` → vuelve a aplicar toda la lista a `company_contacts`.

Con ambos bloques en la misma base PostgreSQL, los triggers de `sql/postgres_schema.sql`
ya marcan los contactos; la propagación de Python es entonces una segunda red de seguridad
(no cambia nada). Con bases separadas o SQLite, es la que hace el trabajo.
"""

from __future__ import annotations

import csv
import io
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timezone
from typing import Any

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.constants import MarketingStatus, OptoutSource
from app.core.logbus import get_logger
from app.core.nit import NitError, nit_base
from app.core.normalizer import normalize_email
from app.database import optout_session, triggers_link_blocks
from app.models import CompanyContact
from app.models_optout import ExcludedContact

log = get_logger("optout")

_CHUNK = 500


def _chunks(values: Sequence[str], size: int = _CHUNK) -> Iterable[Sequence[str]]:
    for start in range(0, len(values), size):
        yield values[start : start + size]


def clean_optout_nit(raw: object) -> str | None:
    """NIT canónico para la lista (base sin DV). Lanza NitError si el formato no es válido."""
    value = nit_base(raw)
    if value is None:
        return None
    if not (3 <= len(value) <= 20) or not all(ch.isalnum() or ch == "-" for ch in value):
        raise NitError("NIT inválido: usa números (y letras o guiones si es extranjero), de 3 a 20 caracteres")
    return value


# --------------------------------------------------------------------------- #
# Consultas
# --------------------------------------------------------------------------- #
def is_email_excluded(email: str, odb: Session | None = None) -> bool:
    """True si el correo declinó recibir publicidad.

    Un correo inválido devuelve False (y de todos modos no se le puede enviar nada).
    """
    normalized = normalize_email(email)
    if normalized is None:
        return False
    if odb is None:
        with optout_session() as own:
            return is_email_excluded(normalized, own)
    return odb.scalar(select(ExcludedContact.id).where(ExcludedContact.email == normalized).limit(1)) is not None


def find_exclusion(odb: Session, email: str | None = None, nit: str | None = None) -> ExcludedContact | None:
    """Exclusión que afecta a un correo o a un NIT (primero por correo, luego por NIT)."""
    normalized = normalize_email(email) if email else None
    if normalized:
        found = odb.scalar(select(ExcludedContact).where(ExcludedContact.email == normalized))
        if found is not None:
            return found
    base = nit_base(nit) if nit else None
    if base:
        return odb.scalar(
            select(ExcludedContact).where(ExcludedContact.nit == base).order_by(ExcludedContact.declined_at).limit(1)
        )
    return None


@dataclass
class EmailCheck:
    sendable: list[str] = field(default_factory=list)
    excluded: list[str] = field(default_factory=list)
    invalid: list[str] = field(default_factory=list)


def check_emails(odb: Session, emails: Iterable[str]) -> EmailCheck:
    """Clasifica una lista de correos para un envío. Conserva el orden y quita repetidos."""
    result = EmailCheck()
    ordered: list[str] = []
    seen: set[str] = set()
    for raw in emails:
        normalized = normalize_email(raw)
        if normalized is None:
            result.invalid.append(str(raw))
            continue
        if normalized not in seen:
            seen.add(normalized)
            ordered.append(normalized)
    blocked: set[str] = set()
    for chunk in _chunks(ordered):
        blocked.update(odb.scalars(select(ExcludedContact.email).where(ExcludedContact.email.in_(chunk))))
    for email in ordered:
        (result.excluded if email in blocked else result.sendable).append(email)
    return result


@dataclass
class Eligibility:
    can_send: bool
    reason: str
    message: str
    exclusion: ExcludedContact | None = None


def marketing_eligibility(contact: CompanyContact, odb: Session) -> Eligibility:
    """¿Se le puede enviar publicidad a este contacto empresarial?"""
    if not contact.corporate_email:
        return Eligibility(False, "NO_EMAIL", "El contacto no tiene correo empresarial")
    exclusion = find_exclusion(odb, contact.corporate_email, contact.nit)
    if exclusion is not None:
        if exclusion.email == contact.corporate_email:
            return Eligibility(False, "EMAIL_EXCLUDED", "El correo declinó recibir publicidad", exclusion)
        return Eligibility(False, "NIT_EXCLUDED", "La empresa (NIT) declinó recibir publicidad", exclusion)
    if contact.marketing_status == MarketingStatus.UNSUBSCRIBED:
        return Eligibility(False, "STATUS_UNSUBSCRIBED", "El contacto está marcado como dado de baja")
    if contact.marketing_status == MarketingStatus.BOUNCED:
        return Eligibility(False, "STATUS_BOUNCED", "El correo del contacto rebota")
    return Eligibility(True, "OK", "Se le puede enviar publicidad")


# --------------------------------------------------------------------------- #
# Propagación hacia company_contacts (bloque 1)
# --------------------------------------------------------------------------- #
def propagate_to_contacts(db: Session, emails: Iterable[str | None], nits: Iterable[str | None]) -> int:
    """Marca como 'unsubscribed' los contactos con esos correos o NIT. Devuelve filas cambiadas."""
    email_list = sorted({e for e in emails if e})
    nit_list = sorted({n for n in nits if n})
    changed = 0
    for chunk in _chunks(email_list):
        changed += _mark(db, CompanyContact.corporate_email.in_(chunk))
    for chunk in _chunks(nit_list):
        changed += _mark(db, CompanyContact.nit.in_(chunk))
    db.commit()
    return changed


def _mark(db: Session, condition) -> int:  # type: ignore[no-untyped-def]
    stmt = (
        update(CompanyContact)
        .where(CompanyContact.marketing_status != MarketingStatus.UNSUBSCRIBED, condition)
        .values(marketing_status=MarketingStatus.UNSUBSCRIBED)
        .execution_options(synchronize_session=False)
    )
    return db.execute(stmt).rowcount or 0


def count_matching_contacts(db: Session, email: str | None, nit: str | None) -> int:
    conditions = []
    if email:
        conditions.append(CompanyContact.corporate_email == email)
    if nit:
        conditions.append(CompanyContact.nit == nit)
    if not conditions:
        return 0
    return db.scalar(select(func.count(CompanyContact.id)).where(or_(*conditions))) or 0


def count_contacts_for(db: Session, emails: Iterable[str | None], nits: Iterable[str | None]) -> int:
    """Contactos empresariales afectados por una lista de correos/NIT (sin contar dos veces)."""
    ids: set[uuid.UUID] = set()
    for chunk in _chunks(sorted({e for e in emails if e})):
        ids.update(db.scalars(select(CompanyContact.id).where(CompanyContact.corporate_email.in_(chunk))))
    for chunk in _chunks(sorted({n for n in nits if n})):
        ids.update(db.scalars(select(CompanyContact.id).where(CompanyContact.nit.in_(chunk))))
    return len(ids)


def resync_marketing_status(db: Session, odb: Session) -> int:
    """Re-aplica toda la lista de exclusión sobre company_contacts. Devuelve filas cambiadas."""
    if triggers_link_blocks():
        changed = int(db.scalar(text("SELECT optout.resync_company_contacts()")) or 0)
        db.commit()
    else:
        changed = 0
        last_id: uuid.UUID | None = None
        while True:  # recorre la lista por páginas para no cargarla entera en memoria
            stmt = select(ExcludedContact.id, ExcludedContact.email, ExcludedContact.nit).order_by(ExcludedContact.id)
            if last_id is not None:
                stmt = stmt.where(ExcludedContact.id > last_id)
            rows = odb.execute(stmt.limit(2000)).all()
            if not rows:
                break
            changed += propagate_to_contacts(db, (r.email for r in rows), (r.nit for r in rows))
            last_id = rows[-1].id
    log.info("Re-sincronización de la lista de exclusión: %d contacto(s) marcados como 'unsubscribed'", changed)
    return changed


# --------------------------------------------------------------------------- #
# Registro
# --------------------------------------------------------------------------- #
@dataclass
class RegistrationResult:
    exclusion: ExcludedContact
    created: bool
    contacts_affected: int  # contactos empresariales con ese correo/NIT (ya quedan 'unsubscribed')


def register_exclusion(
    odb: Session,
    db: Session,
    *,
    email: str,
    nit: str | None = None,
    reason: str | None = None,
    source: OptoutSource = OptoutSource.MANUAL,
    campaign_ref: str | None = None,
    declined_at: datetime | None = None,
    notes: str | None = None,
    registered_by: uuid.UUID | None = None,
) -> RegistrationResult:
    """Registra una baja. Si el correo ya estaba excluido, no duplica y devuelve el registro previo."""
    normalized = normalize_email(email)
    if normalized is None:
        raise ValueError("Correo inválido")
    clean_nit = clean_optout_nit(nit)

    existing = odb.scalar(select(ExcludedContact).where(ExcludedContact.email == normalized))
    created = False
    if existing is None:
        row = ExcludedContact(
            email=normalized,
            nit=clean_nit,
            reason=reason,
            source=source,
            campaign_ref=campaign_ref,
            declined_at=declined_at or datetime.now(timezone.utc),
            notes=notes,
            registered_by=registered_by,
        )
        odb.add(row)
        try:
            odb.commit()
            existing, created = row, True
        except IntegrityError:  # otra petición lo registró al mismo tiempo
            odb.rollback()
            existing = odb.scalar(select(ExcludedContact).where(ExcludedContact.email == normalized))
            if existing is None:  # pragma: no cover - otra restricción
                raise
    propagate_to_contacts(db, [normalized], [existing.nit])
    matching = count_matching_contacts(db, normalized, existing.nit)
    if created:
        log.info(
            "Exclusión registrada: %s%s (origen %s) · %d contacto(s) afectados",
            normalized,
            f" + NIT {existing.nit}" if existing.nit else "",
            existing.source.value,
            matching,
        )
    return RegistrationResult(existing, created, matching)


# --------------------------------------------------------------------------- #
# Importación masiva
# --------------------------------------------------------------------------- #
_COLUMN_ALIASES = {
    "email": "email", "correo": "email", "e-mail": "email", "mail": "email", "correo_electronico": "email",
    "nit": "nit", "documento": "nit",
    "reason": "reason", "motivo": "reason", "razon": "reason",
    "campaign_ref": "campaign_ref", "campaign": "campaign_ref", "campana": "campaign_ref", "campaña": "campaign_ref",
    "declined_at": "declined_at", "fecha": "declined_at", "fecha_baja": "declined_at", "date": "declined_at",
    "notes": "notes", "notas": "notes", "observaciones": "notes",
}


def parse_optout_csv(content: str) -> list[dict[str, Any]]:
    """Lee un CSV con encabezados (email/correo, nit, reason/motivo, ...). Admite `,` o `;`."""
    content = content.lstrip("﻿")
    sample = content[:4096]
    delimiter = ";" if sample.count(";") > sample.count(",") else ","
    reader = csv.DictReader(io.StringIO(content), delimiter=delimiter)
    if not reader.fieldnames:
        return []
    mapping = {
        name: _COLUMN_ALIASES.get(name.strip().lower().replace(" ", "_"))
        for name in reader.fieldnames
        if name
    }
    if "email" not in mapping.values():
        # Sin encabezado reconocible: primera columna = correo
        reader = csv.reader(io.StringIO(content), delimiter=delimiter)
        return [{"email": row[0]} for row in reader if row and row[0].strip()]
    rows: list[dict[str, Any]] = []
    for raw in reader:
        row = {mapping[k]: (v or "").strip() for k, v in raw.items() if k in mapping and mapping[k]}
        if any(row.values()):
            rows.append(row)
    return rows


def _parse_declined_at(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, date):
        return datetime.combine(value, time(), tzinfo=timezone.utc)
    text_value = str(value).strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text_value)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(text_value, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    raise ValueError(f"fecha no reconocida: {value!r} (usa AAAA-MM-DD)")


def _text(value: Any, limit: int) -> str | None:
    if value is None:
        return None
    cleaned = str(value).strip()
    return cleaned[:limit] if cleaned else None


@dataclass
class ImportSummary:
    received: int = 0
    inserted: int = 0
    already_excluded: int = 0
    duplicates_in_file: int = 0
    invalid: list[dict[str, Any]] = field(default_factory=list)
    contacts_affected: int = 0


def import_exclusions(
    odb: Session,
    db: Session,
    rows: Sequence[dict[str, Any]],
    *,
    source: OptoutSource = OptoutSource.IMPORT,
    registered_by: uuid.UUID | None = None,
) -> ImportSummary:
    summary = ImportSummary(received=len(rows))
    prepared: dict[str, ExcludedContact] = {}
    for index, raw in enumerate(rows, start=1):
        email = normalize_email(raw.get("email"))
        if email is None:
            summary.invalid.append({"row": index, "value": _text(raw.get("email"), 254), "error": "correo inválido"})
            continue
        if email in prepared:
            summary.duplicates_in_file += 1
            continue
        try:
            nit = clean_optout_nit(raw.get("nit"))
            declined = _parse_declined_at(raw.get("declined_at"))
        except ValueError as exc:
            summary.invalid.append({"row": index, "value": email, "error": str(exc)})
            continue
        prepared[email] = ExcludedContact(
            email=email,
            nit=nit,
            reason=_text(raw.get("reason"), 500),
            source=source,
            campaign_ref=_text(raw.get("campaign_ref"), 120),
            declined_at=declined or datetime.now(timezone.utc),
            notes=_text(raw.get("notes"), 10_000),
            registered_by=registered_by,
        )

    emails = list(prepared)
    existing: set[str] = set()
    for chunk in _chunks(emails):
        existing.update(odb.scalars(select(ExcludedContact.email).where(ExcludedContact.email.in_(chunk))))
    new_rows = [row for email, row in prepared.items() if email not in existing]
    summary.already_excluded = len(existing)

    if new_rows:
        odb.add_all(new_rows)
        try:
            odb.commit()
            summary.inserted = len(new_rows)
        except IntegrityError:  # carrera con otra importación: fila por fila
            odb.rollback()
            for row in new_rows:
                odb.add(row)
                try:
                    odb.commit()
                    summary.inserted += 1
                except IntegrityError:
                    odb.rollback()
                    summary.already_excluded += 1

    nits = [row.nit for row in prepared.values()]
    propagate_to_contacts(db, emails, nits)
    summary.contacts_affected = count_contacts_for(db, emails, nits)
    log.info(
        "Importación de exclusiones (%s): %d nuevas, %d ya existían, %d inválidas · %d contacto(s) afectados",
        source.value,
        summary.inserted,
        summary.already_excluded,
        len(summary.invalid),
        summary.contacts_affected,
    )
    return summary
