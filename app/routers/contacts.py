from __future__ import annotations

import csv
import io
import json
import math
import re
from collections.abc import Iterator
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from fastapi.responses import StreamingResponse
from sqlalchemy import Select, func, or_, select
from sqlalchemy.orm import Session

from app.constants import ServiceOrigin
from app.core.logbus import get_logger
from app.database import SessionLocal, get_db
from app.models import Contact
from app.schemas.contact import ContactOut, ContactPage
from app.security import require_admin

router = APIRouter(prefix="/api/contacts", tags=["contacts"], dependencies=[Depends(require_admin)])
log = get_logger("contacts")

SortField = Literal["created_at", "email", "phone", "service_origin", "id"]
HasFilter = Literal["email", "phone", "both"]

_EXPORT_FIELDS = ["id", "email", "phone", "source_url", "service_origin", "batch_id", "extracted_by", "created_at"]


def _filtered(
    stmt: Select,
    q: str | None,
    service_origin: str | None,
    batch_id: str | None,
    has: str | None,
) -> Select:
    if q and q.strip():
        term = q.strip()
        like = f"%{term.lower()}%"
        conditions = [
            func.lower(Contact.email).like(like),
            Contact.phone.like(f"%{term}%"),
            func.lower(Contact.source_url).like(like),
        ]
        digits = re.sub(r"\D", "", term)
        if len(digits) >= 3:
            conditions.append(Contact.phone.like(f"%{digits}%"))
        stmt = stmt.where(or_(*conditions))
    if service_origin:
        stmt = stmt.where(Contact.service_origin == service_origin)
    if batch_id:
        stmt = stmt.where(Contact.batch_id == batch_id)
    if has == "email":
        stmt = stmt.where(Contact.email.is_not(None))
    elif has == "phone":
        stmt = stmt.where(Contact.phone.is_not(None))
    elif has == "both":
        stmt = stmt.where(Contact.email.is_not(None), Contact.phone.is_not(None))
    return stmt


def _ordered(stmt: Select, sort: str, order: str) -> Select:
    column = getattr(Contact, sort)
    primary = column.asc() if order == "asc" else column.desc()
    return stmt.order_by(primary, Contact.id.desc())


@router.get("", response_model=ContactPage, summary="Lista paginada con búsqueda y filtro por origen")
def list_contacts(
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=200),
    q: str | None = Query(None, description="Busca en correo, teléfono o URL"),
    service_origin: ServiceOrigin | None = Query(None),
    batch_id: str | None = Query(None),
    has: HasFilter | None = Query(None),
    sort: SortField = Query("created_at"),
    order: Literal["asc", "desc"] = Query("desc"),
    db: Session = Depends(get_db),
) -> ContactPage:
    base = _filtered(select(Contact), q, service_origin, batch_id, has)
    total = db.scalar(select(func.count()).select_from(base.subquery())) or 0
    pages = max(1, math.ceil(total / page_size)) if total else 1
    rows = db.execute(_ordered(base, sort, order).offset((page - 1) * page_size).limit(page_size)).scalars().all()
    return ContactPage(
        items=[ContactOut.model_validate(r) for r in rows],
        total=total,
        page=page,
        page_size=page_size,
        pages=pages,
    )


def _row_dict(row: Contact) -> dict:
    return {
        "id": row.id,
        "email": row.email,
        "phone": row.phone,
        "source_url": row.source_url,
        "service_origin": row.service_origin,
        "batch_id": row.batch_id,
        "extracted_by": row.extracted_by,
        "created_at": row.created_at.isoformat().replace("+00:00", "Z") if row.created_at else None,
    }


@router.get("/export", summary="Exporta contactos en CSV o JSON (descarga directa)")
def export_contacts(
    format: Literal["csv", "json"] = Query("csv"),
    q: str | None = Query(None),
    service_origin: ServiceOrigin | None = Query(None),
    batch_id: str | None = Query(None),
    has: HasFilter | None = Query(None),
) -> StreamingResponse:
    stmt = _ordered(_filtered(select(Contact), q, service_origin, batch_id, has), "created_at", "desc")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    filename = f"contacts_{stamp}.{format}"

    def iter_rows() -> Iterator[Contact]:
        with SessionLocal() as db:
            for row in db.execute(stmt.execution_options(yield_per=1000)).scalars():
                yield row

    def csv_stream() -> Iterator[str]:
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=_EXPORT_FIELDS)
        buffer.write("﻿")  # BOM para que Excel detecte UTF-8
        writer.writeheader()
        count = 0
        for row in iter_rows():
            writer.writerow(_row_dict(row))
            count += 1
            if count % 500 == 0:
                yield buffer.getvalue()
                buffer.seek(0)
                buffer.truncate(0)
        yield buffer.getvalue()

    def json_stream() -> Iterator[str]:
        yield "["
        first = True
        for row in iter_rows():
            yield ("" if first else ",") + "\n  " + json.dumps(_row_dict(row), ensure_ascii=False)
            first = False
        yield "\n]\n"

    filters = ", ".join(
        f"{k}={v}" for k, v in {"q": q, "origen": service_origin, "lote": batch_id, "tipo": has}.items() if v
    )
    log.info("Exportación %s solicitada%s", format.upper(), f" ({filters})" if filters else "")
    media = "text/csv; charset=utf-8" if format == "csv" else "application/json; charset=utf-8"
    return StreamingResponse(
        csv_stream() if format == "csv" else json_stream(),
        media_type=media,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.delete("/{contact_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Elimina un contacto")
def delete_contact(contact_id: int, db: Session = Depends(get_db)) -> Response:
    row = db.get(Contact, contact_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Contacto no encontrado")
    label = row.email or row.phone
    db.delete(row)
    db.commit()
    log.info("Contacto eliminado: %s (id %d)", label, contact_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
