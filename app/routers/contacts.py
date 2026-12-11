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
from app.core.classify import UNKNOWN
from app.core.logbus import get_logger
from app.database import SessionLocal, get_db
from app.models import Contact
from app.schemas.contact import ContactOut, ContactPage
from app.security import require_admin

router = APIRouter(prefix="/api/contacts", tags=["contacts"], dependencies=[Depends(require_admin)])
log = get_logger("contacts")

SortField = Literal["created_at", "email", "phone", "service_origin", "id"]
HasFilter = Literal["email", "phone", "both"]

_EXPORT_FIELDS = [
    "id", "email", "phone", "source_url", "service_origin", "batch_id", "extracted_by", "created_at",
    "country", "sector", "prospect_level", "class_source",
]


def _filtered(
    stmt: Select,
    q: str | None,
    service_origin: str | None,
    batch_id: str | None,
    has: str | None,
    suppressed: bool | None = None,
    country: str | None = None,
    sector: str | None = None,
    level: str | None = None,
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
    if country:
        value = country.strip()
        stmt = stmt.where(Contact.country.is_(None) if value == UNKNOWN else Contact.country == value.upper())
    if sector:
        value = sector.strip()
        stmt = stmt.where(Contact.sector.is_(None) if value == UNKNOWN else Contact.sector == value.lower())
    if level:
        stmt = stmt.where(Contact.prospect_level == level.strip().upper())
    if suppressed is True:
        stmt = stmt.where(Contact.suppressed_at.is_not(None))
    elif suppressed is False:
        stmt = stmt.where(Contact.suppressed_at.is_(None))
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
    suppressed: bool | None = Query(
        None, description="true: solo los que están en la lista de exclusión · false: solo los no excluidos"
    ),
    country: str | None = Query(None, max_length=8, description="Código del país (CO, MX…) o 'unknown'"),
    sector: str | None = Query(None, max_length=40, description="Sector (ferreterias, restaurantes…) o 'unknown'"),
    level: str | None = Query(None, max_length=8, description="Nivel del perfil Parze (A, B, C)"),
    sort: SortField = Query("created_at"),
    order: Literal["asc", "desc"] = Query("desc"),
    db: Session = Depends(get_db),
) -> ContactPage:
    base = _filtered(select(Contact), q, service_origin, batch_id, has, suppressed, country, sector, level)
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


def _row_dict(row: Contact, include_suppressed: bool = False) -> dict:
    data = {
        "id": row.id,
        "email": row.email,
        "phone": row.phone,
        "source_url": row.source_url,
        "service_origin": row.service_origin,
        "batch_id": row.batch_id,
        "extracted_by": row.extracted_by,
        "created_at": row.created_at.isoformat().replace("+00:00", "Z") if row.created_at else None,
        "country": row.country,
        "sector": row.sector,
        "prospect_level": row.prospect_level,
        "class_source": row.class_source,
    }
    if include_suppressed:
        data["suppressed_at"] = row.suppressed_at.isoformat().replace("+00:00", "Z") if row.suppressed_at else None
        data["suppressed_reason"] = row.suppressed_reason
    return data


@router.get("/export", summary="Exporta contactos en CSV o JSON (descarga directa)")
def export_contacts(
    format: Literal["csv", "json"] = Query("csv"),
    q: str | None = Query(None),
    service_origin: ServiceOrigin | None = Query(None),
    batch_id: str | None = Query(None),
    has: HasFilter | None = Query(None),
    include_suppressed: bool = Query(
        False, description="Incluir los contactos que están en la lista de exclusión (por defecto se omiten)"
    ),
    country: str | None = Query(None, max_length=8),
    sector: str | None = Query(None, max_length=40),
    level: str | None = Query(None, max_length=8),
) -> StreamingResponse:
    suppressed_filter = None if include_suppressed else False
    stmt = _ordered(
        _filtered(select(Contact), q, service_origin, batch_id, has, suppressed_filter, country, sector, level),
        "created_at",
        "desc",
    )
    fields = _EXPORT_FIELDS + (["suppressed_at", "suppressed_reason"] if include_suppressed else [])
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    filename = f"contacts_{stamp}.{format}"

    def iter_rows() -> Iterator[Contact]:
        with SessionLocal() as db:
            for row in db.execute(stmt.execution_options(yield_per=1000)).scalars():
                yield row

    def csv_stream() -> Iterator[str]:
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=fields)
        buffer.write("﻿")  # BOM para que Excel detecte UTF-8
        writer.writeheader()
        count = 0
        for row in iter_rows():
            writer.writerow(_row_dict(row, include_suppressed))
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
            yield ("" if first else ",") + "\n  " + json.dumps(_row_dict(row, include_suppressed), ensure_ascii=False)
            first = False
        yield "\n]\n"

    filters = ", ".join(
        f"{k}={v}"
        for k, v in {
            "q": q, "origen": service_origin, "lote": batch_id, "tipo": has,
            "país": country, "sector": sector, "nivel": level,
            "con_excluidos": "sí" if include_suppressed else None,
        }.items()
        if v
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
