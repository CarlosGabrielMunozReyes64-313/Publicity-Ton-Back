"""CRUD de contactos empresariales (company_contacts).

Permisos: viewer lee · operator crea y edita · admin además elimina.
Cada alta o edición se cruza con la lista de exclusión: si el correo o el NIT declinaron
recibir publicidad, el contacto se guarda como 'unsubscribed' y no se puede reactivar.
"""

from __future__ import annotations

import math
import re
import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy import Select, exists, func, or_, select, type_coerce
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.constants import LeadSource, MarketingStatus
from app.core.errors import api_error, constraint_name, db_error_message
from app.core.logbus import get_logger
from app.core.nit import NitError, format_nit, normalize_nit
from app.core.optout import find_exclusion, marketing_eligibility
from app.crm.audit import Actor, add_event
from app.database import get_db, get_optout_db, is_postgres
from app.models import AppUser, CompanyContact
from app.schemas.company_contact import (
    CompanyContactCreate,
    CompanyContactOut,
    CompanyContactPage,
    CompanyContactUpdate,
    EligibilityOut,
)
from app.security import require_approved_admin, require_operator, require_viewer

router = APIRouter(prefix="/api/company-contacts", tags=["company contacts"])
log = get_logger("contacts")

SortField = Literal["created_at", "updated_at", "company_name", "city", "marketing_status"]

_EXCLUDED_MESSAGE = (
    "Este correo o NIT está en la lista de exclusión publicitaria: el contacto se mantiene como "
    "'unsubscribed'. Solo un admin puede retirar la exclusión si el titular vuelve a autorizar."
)


def _get(db: Session, contact_id: uuid.UUID) -> CompanyContact:
    contact = db.get(CompanyContact, contact_id)
    if contact is None:
        raise api_error(status.HTTP_404_NOT_FOUND, "CONTACT_NOT_FOUND", "Contacto empresarial no encontrado")
    return contact


def _commit(db: Session, nit: str | None) -> None:
    """Confirma y traduce las restricciones de la base a errores claros."""
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        name = constraint_name(exc) or ""
        if name == "uq_company_contacts_nit":
            owner = db.scalar(select(CompanyContact.company_name).where(CompanyContact.nit == nit)) if nit else None
            suffix = f" ({owner})" if owner else ""
            raise api_error(
                status.HTTP_409_CONFLICT, "NIT_DUPLICATE", f"Ya existe una empresa con el NIT {nit}{suffix}"
            ) from exc
        if name == "ck_company_contacts_optout":
            raise api_error(status.HTTP_409_CONFLICT, "CONTACT_EXCLUDED", _EXCLUDED_MESSAGE) from exc
        if name == "ck_company_contacts_nit_dv":
            raise api_error(422, "NIT_INVALID", db_error_message(exc)) from exc
        if name == "ck_company_contacts_channel":
            raise api_error(422, "CHANNEL_REQUIRED", "Indica al menos el correo de la empresa o el teléfono") from exc
        raise api_error(status.HTTP_409_CONFLICT, "CONSTRAINT_VIOLATION", db_error_message(exc)) from exc


def _filtered(
    stmt: Select,
    *,
    q: str | None,
    marketing_status: MarketingStatus | None,
    city: str | None,
    industry: str | None,
    country: str | None,
    created_by: uuid.UUID | None,
    lead_source: LeadSource | None = None,
    tag: str | None = None,
) -> Select:
    if q and q.strip():
        term = q.strip().lower()
        like = f"%{term}%"
        conditions = [
            func.lower(CompanyContact.company_name).like(like),
            CompanyContact.corporate_email.like(like),
            func.lower(CompanyContact.contact_name).like(like),
        ]
        nit_term = re.sub(r"[\s.,]", "", term).split("-")[0]
        if len(nit_term) >= 3:
            conditions.append(CompanyContact.nit.like(f"%{nit_term.upper()}%"))
        stmt = stmt.where(or_(*conditions))
    if marketing_status:
        stmt = stmt.where(CompanyContact.marketing_status == marketing_status)
    if city:
        stmt = stmt.where(func.lower(CompanyContact.city) == city.strip().lower())
    if industry:
        stmt = stmt.where(func.lower(CompanyContact.industry) == industry.strip().lower())
    if country:
        stmt = stmt.where(CompanyContact.country == country.strip().upper())
    if created_by:
        stmt = stmt.where(CompanyContact.created_by == created_by)
    if lead_source:
        stmt = stmt.where(CompanyContact.lead_source == lead_source.value)
    if tag and tag.strip():
        value = tag.strip().lower()
        if is_postgres():
            stmt = stmt.where(type_coerce(CompanyContact.tags, JSONB).contains([value]))  # jsonb @> (índice GIN)
        else:  # SQLite: json_each recorre el arreglo (las tildes se guardan escapadas en el JSON)
            elements = func.json_each(CompanyContact.tags).table_valued("value")
            stmt = stmt.where(exists(select(1).select_from(elements).where(elements.c.value == value)))
    return stmt


@router.get("", response_model=CompanyContactPage, summary="Listar contactos empresariales")
def list_company_contacts(
    q: str | None = Query(None, max_length=200, description="Busca en razón social, NIT, correo y nombre de contacto"),
    marketing_status: MarketingStatus | None = Query(None),
    city: str | None = Query(None, max_length=120),
    industry: str | None = Query(None, max_length=120),
    country: str | None = Query(None, min_length=2, max_length=2),
    lead_source: LeadSource | None = Query(None),
    tag: str | None = Query(None, max_length=60, description="Contactos con esta etiqueta"),
    mine: bool = Query(False, description="Solo los que creé yo"),
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=200),
    sort: SortField = Query("created_at"),
    order: Literal["asc", "desc"] = Query("desc"),
    user: AppUser = Depends(require_viewer),
    db: Session = Depends(get_db),
) -> CompanyContactPage:
    stmt = _filtered(
        select(CompanyContact),
        q=q,
        marketing_status=marketing_status,
        city=city,
        industry=industry,
        country=country,
        created_by=user.id if mine else None,
        lead_source=lead_source,
        tag=tag,
    )
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    column = getattr(CompanyContact, sort)
    ordered = stmt.order_by(column.asc() if order == "asc" else column.desc(), CompanyContact.id)
    rows = db.scalars(ordered.offset((page - 1) * page_size).limit(page_size)).all()
    return CompanyContactPage(
        items=[CompanyContactOut.model_validate(row) for row in rows],
        total=total,
        page=page,
        page_size=page_size,
        pages=max(1, math.ceil(total / page_size)),
    )


@router.post(
    "",
    response_model=CompanyContactOut,
    status_code=status.HTTP_201_CREATED,
    summary="Crear contacto empresarial",
)
def create_company_contact(
    payload: CompanyContactCreate,
    user: AppUser = Depends(require_operator),
    db: Session = Depends(get_db),
    odb: Session = Depends(get_optout_db),
) -> CompanyContact:
    marketing = payload.marketing_status or MarketingStatus.ACTIVE
    if find_exclusion(odb, payload.corporate_email, payload.nit_base) is not None:
        if "marketing_status" in payload.model_fields_set and payload.marketing_status == MarketingStatus.ACTIVE:
            raise api_error(status.HTTP_409_CONFLICT, "CONTACT_EXCLUDED", _EXCLUDED_MESSAGE)
        marketing = MarketingStatus.UNSUBSCRIBED

    contact = CompanyContact(
        id=uuid.uuid4(),  # id conocido antes de confirmar: la auditoría va en la misma transacción
        company_name=payload.company_name,
        nit=payload.nit_base,
        nit_dv=payload.nit_dv,
        corporate_email=payload.corporate_email,
        phone_number=payload.phone_number,
        secondary_phone=payload.secondary_phone,
        contact_name=payload.contact_name,
        role_title=payload.role_title,
        industry=payload.industry,
        city=payload.city,
        country=payload.country or "CO",
        website=payload.website,
        notes=payload.notes,
        marketing_status=marketing,
        lead_source=(payload.lead_source or LeadSource.MANUAL).value,
        tags=payload.tags or [],
        created_by=user.id,
        updated_by=user.id,
    )
    db.add(contact)
    add_event(
        db, "company_contact.create", actor=Actor.user(user), entity_type="company_contact", entity_id=contact.id,
        summary=f"Contacto empresarial creado: {contact.company_name}",
        details={"nit": contact.nit, "corporate_email": contact.corporate_email,
                 "marketing_status": contact.marketing_status.value, "lead_source": contact.lead_source},
    )
    _commit(db, payload.nit_base)
    db.refresh(contact)  # recoge lo que hayan ajustado los triggers de PostgreSQL
    log.info(
        "Contacto empresarial creado por %s: %s%s",
        user.email,
        contact.company_name,
        f" (NIT {format_nit(contact.nit, contact.nit_dv)})" if contact.nit else "",
    )
    return contact


@router.get("/{contact_id}", response_model=CompanyContactOut, summary="Detalle de un contacto empresarial")
def get_company_contact(
    contact_id: uuid.UUID,
    _user: AppUser = Depends(require_viewer),
    db: Session = Depends(get_db),
) -> CompanyContact:
    return _get(db, contact_id)


@router.patch("/{contact_id}", response_model=CompanyContactOut, summary="Editar contacto empresarial (parcial)")
def update_company_contact(
    contact_id: uuid.UUID,
    payload: CompanyContactUpdate,
    user: AppUser = Depends(require_operator),
    db: Session = Depends(get_db),
    odb: Session = Depends(get_optout_db),
) -> CompanyContact:
    contact = _get(db, contact_id)
    data = payload.model_dump(exclude_unset=True)

    for required in ("company_name", "marketing_status"):
        if required in data and data[required] is None:
            raise api_error(422, "FIELD_REQUIRED", f"El campo {required} no puede quedar vacío")
    if "country" in data and data["country"] is None:
        data["country"] = "CO"

    # NIT (y su DV) dependen del país: se recalculan si cambia cualquiera de los dos
    if "nit" in data or "country" in data:
        country = data.get("country", contact.country)
        raw_nit = data["nit"] if "nit" in data else format_nit(contact.nit, contact.nit_dv)
        try:
            contact.nit, contact.nit_dv = normalize_nit(raw_nit, country)
        except NitError as exc:
            raise api_error(422, "NIT_INVALID", str(exc)) from exc

    for field in (
        "company_name",
        "corporate_email",
        "phone_number",
        "secondary_phone",
        "contact_name",
        "role_title",
        "industry",
        "city",
        "country",
        "website",
        "notes",
    ):
        if field in data:
            setattr(contact, field, data[field].strip() if field == "company_name" else data[field])
    if "lead_source" in data:
        contact.lead_source = LeadSource(data["lead_source"] or LeadSource.MANUAL).value
    if "tags" in data:
        contact.tags = data["tags"] or []

    if not contact.corporate_email and not contact.phone_number:
        db.rollback()
        raise api_error(422, "CHANNEL_REQUIRED", "Indica al menos el correo de la empresa o el teléfono")

    requested = data.get("marketing_status")
    if find_exclusion(odb, contact.corporate_email, contact.nit) is not None:
        if requested == MarketingStatus.ACTIVE:
            db.rollback()
            raise api_error(status.HTTP_409_CONFLICT, "CONTACT_EXCLUDED", _EXCLUDED_MESSAGE)
        contact.marketing_status = MarketingStatus.UNSUBSCRIBED
    elif requested is not None:
        contact.marketing_status = requested

    contact.updated_by = user.id
    add_event(
        db, "company_contact.update", actor=Actor.user(user), entity_type="company_contact", entity_id=contact.id,
        summary=f"Contacto empresarial editado: {contact.company_name}",
        details={"fields": sorted(data.keys()), "marketing_status": contact.marketing_status.value},
    )
    _commit(db, contact.nit)
    db.refresh(contact)
    return contact


@router.delete(
    "/{contact_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Eliminar contacto empresarial (solo admin)",
)
def delete_company_contact(
    contact_id: uuid.UUID,
    admin: AppUser = Depends(require_approved_admin),
    db: Session = Depends(get_db),
) -> Response:
    contact = _get(db, contact_id)
    name = contact.company_name
    add_event(
        db, "company_contact.delete", actor=Actor.user(admin), entity_type="company_contact", entity_id=contact.id,
        summary=f"Contacto empresarial eliminado: {name}",
        details={"nit": contact.nit, "corporate_email": contact.corporate_email},
    )
    db.delete(contact)
    db.commit()
    log.warning("Contacto empresarial eliminado por %s: %s", admin.email, name)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/{contact_id}/marketing-eligibility",
    response_model=EligibilityOut,
    summary="¿Se le puede enviar publicidad a este contacto?",
)
def contact_marketing_eligibility(
    contact_id: uuid.UUID,
    _user: AppUser = Depends(require_viewer),
    db: Session = Depends(get_db),
    odb: Session = Depends(get_optout_db),
) -> EligibilityOut:
    contact = _get(db, contact_id)
    result = marketing_eligibility(contact, odb)
    return EligibilityOut(
        contact_id=contact.id,
        can_send=result.can_send,
        reason=result.reason,
        message=result.message,
        excluded_since=result.exclusion.declined_at if result.exclusion else None,
    )
