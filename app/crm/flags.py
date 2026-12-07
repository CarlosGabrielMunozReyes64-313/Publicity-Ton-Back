"""Marca en `contacts` (datos recolectados por el webhook y el scraper) lo que está excluido.

- Al registrar una baja: `flag_matching` marca solo los contactos afectados por esas bajas.
- `resync_flags`: recorre toda la tabla y deja las marcas iguales a la lista actual (marca y
  desmarca); se usa en POST /api/optout/resync, /api/crm/compliance/resync y al retirar una baja.
- `purge_suppressed`: borra definitivamente los contactos marcados (supresión de datos).

Un contacto marcado no se exporta (salvo `include_suppressed=true`) y aparece con
`suppressed = true` en el listado.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session

from app.core.logbus import get_logger
from app.crm.suppression import SuppressionIndex
from app.models import Contact

log = get_logger("crm")

_CHUNK = 500
_PAGE = 1000


def _phone_key_expr(db: Session):  # type: ignore[no-untyped-def]
    """Últimos 10 dígitos de contacts.phone ('+573001234567' → '3001234567') en SQL."""
    digits = func.replace(Contact.phone, "+", "")
    if db.get_bind().dialect.name == "postgresql":
        return func.right(digits, 10)
    return func.substr(digits, -10)


def _apply(row: Contact, index: SuppressionIndex, now: datetime, *, clear: bool) -> int:
    hit = index.match(row.email, row.phone)
    if hit is not None:
        if row.suppressed_at is None or row.suppressed_reason != hit.reason:
            row.suppressed_at = row.suppressed_at or now
            row.suppressed_reason = hit.reason
            return 1
    elif clear and row.suppressed_at is not None:
        row.suppressed_at = None
        row.suppressed_reason = None
        return -1
    return 0


def flag_matching(db: Session, index: SuppressionIndex) -> int:
    """Marca los contactos que coinciden con un índice pequeño (bajas recién registradas)."""
    if index.empty:
        return 0
    groups = []
    emails = sorted(index.emails)
    for start in range(0, len(emails), _CHUNK):
        groups.append(Contact.email.in_(emails[start : start + _CHUNK]))
    keys = sorted(index.phone_keys)
    key_expr = _phone_key_expr(db)
    for start in range(0, len(keys), _CHUNK):
        groups.append(key_expr.in_(keys[start : start + _CHUNK]))
    for domain in sorted(index.domains):
        groups.append(or_(Contact.email.like(f"%@{domain}"), Contact.email.like(f"%@%.{domain}")))

    now = datetime.now(timezone.utc)
    flagged = 0
    seen: set[int] = set()
    for condition in groups:
        for row in db.scalars(select(Contact).where(Contact.suppressed_at.is_(None), condition)):
            if row.id in seen:
                continue
            seen.add(row.id)
            flagged += max(0, _apply(row, index, now, clear=False))
    db.commit()
    if flagged:
        log.info("%d contacto(s) recolectado(s) marcados como excluidos por la lista de exclusión", flagged)
    return flagged


def resync_flags(db: Session, index: SuppressionIndex) -> tuple[int, int]:
    """Recalcula todas las marcas. Devuelve (marcados, desmarcados)."""
    now = datetime.now(timezone.utc)
    flagged = cleared = 0
    last_id = 0
    while True:
        rows = db.scalars(select(Contact).where(Contact.id > last_id).order_by(Contact.id).limit(_PAGE)).all()
        if not rows:
            break
        for row in rows:
            change = _apply(row, index, now, clear=True)
            flagged += change > 0
            cleared += change < 0
        db.commit()
        last_id = rows[-1].id
    if flagged or cleared:
        log.info("Re-sincronización de contactos recolectados: %d marcados, %d desmarcados", flagged, cleared)
    return flagged, cleared


def count_suppressed(db: Session) -> int:
    return db.scalar(select(func.count(Contact.id)).where(Contact.suppressed_at.is_not(None))) or 0


def purge_suppressed(db: Session, *, dry_run: bool = True) -> int:
    """Borra los contactos recolectados marcados como excluidos. Devuelve cuántos (o cuántos serían)."""
    total = count_suppressed(db)
    if dry_run or not total:
        return total
    db.execute(delete(Contact).where(Contact.suppressed_at.is_not(None)))
    db.commit()
    log.warning("%d contacto(s) recolectado(s) excluidos eliminados definitivamente", total)
    return total
