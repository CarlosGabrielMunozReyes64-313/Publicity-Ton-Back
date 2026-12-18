"""API de rutas de envío (/api/mail) y páginas públicas de los botones (/api/mail/r/{token})."""

from __future__ import annotations

import csv
import html
import io
import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Query, Response, status
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.config import settings
from app.core.classify import SECTOR_LABELS
from app.core.errors import api_error
from app.core.logbus import get_logger
from app.database import get_db
from app.chat import codes
from app.mail import engine, inbox, render
from app.mail.links import read_button_token
from app.mail.models import EnrollmentStatus, EventKind, MailEnrollment, MailEvent, MailRoute, MailSender
from app.mail.schemas import (
    OUTCOMES,
    EnabledIn,
    MarkIn,
    PreviewIn,
    PreviewOut,
    RouteIn,
    RouteOut,
    RouteTestIn,
    SenderIn,
    SenderOut,
    SenderTestIn,
)
from app.mail.sealing import seal, unseal
from app.mail.smtp import SendError
from app.models import Contact
from app.security import require_admin

log = get_logger("mail")

router = APIRouter(prefix="/api/mail", tags=["envíos"], dependencies=[Depends(require_admin)])
public_router = APIRouter(prefix="/api/mail", tags=["envíos (público)"])

_pending_cache: dict[tuple[int, str], tuple[float, int]] = {}


def _pending(db: Session, route: MailRoute) -> int:
    key = (route.id, str(route.updated_at))
    hit = _pending_cache.get(key)
    if hit and time.monotonic() - hit[0] < 60:
        return hit[1]
    value = engine.count_pending(db, route)
    _pending_cache[key] = (time.monotonic(), value)
    return value


# --------------------------------------------------------------------------- #
# Estado general
# --------------------------------------------------------------------------- #
@router.get("/status")
def mail_status(db: Session = Depends(get_db)) -> dict:
    config = engine.get_settings_row(db)
    now = engine.utcnow()
    senders = db.scalars(select(MailSender).order_by(MailSender.id)).all()
    capacity = sum(int(s.daily_limit) for s in senders if s.enabled)
    sent_24h = int(
        db.scalar(select(func.count(MailEvent.id)).where(MailEvent.kind == EventKind.SENT, MailEvent.created_at > now - timedelta(hours=24)))
        or 0
    )
    by_status = dict(db.execute(select(MailEnrollment.status, func.count(MailEnrollment.id)).group_by(MailEnrollment.status)).all())
    by_outcome = dict(
        db.execute(
            select(MailEnrollment.outcome, func.count(MailEnrollment.id))
            .where(MailEnrollment.outcome.is_not(None))
            .group_by(MailEnrollment.outcome)
        ).all()
    )
    routes = db.scalars(select(MailRoute).where(MailRoute.enabled.is_(True))).all()
    pending = sum(_pending(db, r) for r in routes)
    return {
        "enabled": config.enabled,
        "engine_running": engine.state.running,
        "tick_seconds": settings.mail_tick_seconds,
        "last_tick_at": engine.state.last_tick_at,
        "last_error": engine.state.last_error,
        "problems": engine.engine_problems(db),
        "sent_24h": sent_24h,
        "capacity_24h": capacity,
        "pending_new": pending,
        "by_status": by_status,
        "by_outcome": by_outcome,
        "variables": render.VARIABLES,
        "outcomes": list(OUTCOMES),
        "levels": list(engine.SELECTABLE_LEVELS),
        "public_base_url": settings.public_base_url,
        "brand": settings.brand_name,
        "inbox": {
            "poll_seconds": settings.mail_imap_poll_seconds,
            "readers": sum(1 for s in senders if s.imap_enabled),
            "last_poll_at": inbox.state.last_poll_at,
            "last_error": inbox.state.last_error,
            "last_summary": inbox.state.last_summary,
        },
    }


@router.put("/status")
def set_mail_status(payload: EnabledIn, db: Session = Depends(get_db)) -> dict:
    config = engine.get_settings_row(db)
    config.enabled = payload.enabled
    db.commit()
    log.warning("Envío de correos %s desde el panel", "ENCENDIDO" if payload.enabled else "apagado")
    return {"enabled": config.enabled}


# --------------------------------------------------------------------------- #
# Buzones
# --------------------------------------------------------------------------- #
def _sender_out(db: Session, sender: MailSender) -> SenderOut:
    out = SenderOut.model_validate(sender)
    out.has_password = unseal(sender.smtp_password) is not None
    out.sent_24h = engine.sent_last_24h(db, sender.id, engine.utcnow())
    out.imap_host_effective = inbox.imap_host_for(sender)
    return out


def _get_sender(db: Session, sender_id: int) -> MailSender:
    sender = db.get(MailSender, sender_id)
    if sender is None:
        raise api_error(status.HTTP_404_NOT_FOUND, "NOT_FOUND", "Buzón no encontrado")
    return sender


def _inbox_identity(sender: MailSender) -> tuple:
    return (inbox.imap_host_for(sender), sender.imap_port, sender.imap_folder, sender.smtp_username, sender.from_email)


def _apply_sender(sender: MailSender, payload: SenderIn) -> None:
    before = _inbox_identity(sender) if sender.id else None
    data = payload.model_dump(exclude={"smtp_password", "clear_password"})
    for key, value in data.items():
        setattr(sender, key, value)
    if payload.clear_password:
        sender.smtp_password = None
    elif payload.smtp_password:
        sender.smtp_password = seal(payload.smtp_password)
    sender.consecutive_failures = 0
    sender.paused_until = None
    sender.imap_error = None
    if before is not None and before != _inbox_identity(sender):
        sender.imap_last_uid = None  # otra bandeja: se vuelve a leer desde MAIL_IMAP_LOOKBACK_DAYS
        sender.imap_uidvalidity = None


@router.get("/senders", response_model=list[SenderOut])
def list_senders(db: Session = Depends(get_db)) -> list[SenderOut]:
    return [_sender_out(db, s) for s in db.scalars(select(MailSender).order_by(MailSender.id)).all()]


@router.post("/senders", response_model=SenderOut, status_code=status.HTTP_201_CREATED)
def create_sender(payload: SenderIn, db: Session = Depends(get_db)) -> SenderOut:
    sender = MailSender(smtp_password=None)
    _apply_sender(sender, payload)
    db.add(sender)
    db.commit()
    log.info("Buzón «%s» creado (%s vía %s:%s)", sender.name, sender.from_email, sender.smtp_host, sender.smtp_port)
    return _sender_out(db, sender)


@router.put("/senders/{sender_id}", response_model=SenderOut)
def update_sender(sender_id: int, payload: SenderIn, db: Session = Depends(get_db)) -> SenderOut:
    sender = _get_sender(db, sender_id)
    _apply_sender(sender, payload)
    db.commit()
    return _sender_out(db, sender)


@router.delete("/senders/{sender_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_sender(sender_id: int, db: Session = Depends(get_db)) -> Response:
    sender = _get_sender(db, sender_id)
    db.execute(update(MailEnrollment).where(MailEnrollment.sender_id == sender_id).values(sender_id=None))
    for route in db.scalars(select(MailRoute)).all():
        if sender_id in (route.sender_ids or []):
            route.sender_ids = [x for x in route.sender_ids if x != sender_id]
    db.delete(sender)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/senders/{sender_id}/test")
def test_sender(sender_id: int, payload: SenderTestIn, db: Session = Depends(get_db)) -> dict:
    sender = _get_sender(db, sender_id)
    step = {
        "key": "prueba",
        "subject": "Prueba de buzón de Publicity-Ton",
        "body": f"Si lees esto, el buzón «{sender.name}» envía bien desde {sender.from_email}.",
        "buttons": [],
    }
    return _send_test(db, sender, step, payload.to, physical_address="(dirección física de la ruta)", route_id=0)


@router.post("/senders/{sender_id}/imap-test")
def test_sender_inbox(sender_id: int, db: Session = Depends(get_db)) -> dict:
    """Comprueba que el buzón deja leer su bandeja (no lee ni marca ningún correo)."""
    sender = _get_sender(db, sender_id)
    try:
        result = inbox.check(inbox.imap_config(sender))
    except inbox.InboxError as exc:
        sender.imap_error = str(exc)[:500]
        db.commit()
        raise api_error(status.HTTP_502_BAD_GATEWAY, "IMAP_ERROR", str(exc)) from exc
    sender.imap_error = None
    db.commit()
    return result


@router.post("/inbox/poll")
def poll_inboxes() -> dict:
    """Revisa ya las bandejas (sin esperar los MAIL_IMAP_POLL_SECONDS)."""
    return inbox.poll_all()


# --------------------------------------------------------------------------- #
# Rutas
# --------------------------------------------------------------------------- #
def _get_route(db: Session, route_id: int) -> MailRoute:
    route = db.get(MailRoute, route_id)
    if route is None:
        raise api_error(status.HTTP_404_NOT_FOUND, "NOT_FOUND", "Ruta no encontrada")
    return route


def _route_out(route: MailRoute) -> RouteOut:
    return RouteOut.model_validate(route)


def _apply_route(route: MailRoute, payload: RouteIn) -> None:
    data = payload.model_dump()
    data["steps"] = [step for step in data["steps"]]
    for key, value in data.items():
        setattr(route, key, value)


@router.get("/routes", response_model=list[RouteOut])
def list_routes(db: Session = Depends(get_db)) -> list[RouteOut]:
    return [_route_out(r) for r in db.scalars(select(MailRoute).order_by(MailRoute.priority, MailRoute.id)).all()]


@router.post("/routes", response_model=RouteOut, status_code=status.HTTP_201_CREATED)
def create_route(payload: RouteIn, db: Session = Depends(get_db)) -> RouteOut:
    route = MailRoute()
    _apply_route(route, payload)
    db.add(route)
    db.commit()
    log.info("Ruta «%s» creada (%d paso(s), %s)", route.name, len(route.steps or []), "activa" if route.enabled else "inactiva")
    return _route_out(route)


@router.get("/routes/{route_id}", response_model=RouteOut)
def get_route(route_id: int, db: Session = Depends(get_db)) -> RouteOut:
    return _route_out(_get_route(db, route_id))


@router.put("/routes/{route_id}", response_model=RouteOut)
def update_route(route_id: int, payload: RouteIn, db: Session = Depends(get_db)) -> RouteOut:
    route = _get_route(db, route_id)
    _apply_route(route, payload)
    route.updated_at = engine.utcnow()
    db.commit()
    return _route_out(route)


@router.delete("/routes/{route_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_route(route_id: int, db: Session = Depends(get_db)) -> Response:
    route = _get_route(db, route_id)
    now = engine.utcnow()
    for enrollment in db.scalars(
        select(MailEnrollment).where(MailEnrollment.route_id == route_id, MailEnrollment.status.in_(EnrollmentStatus.OPEN))
    ):
        engine._finish(db, enrollment, now, "La ruta se eliminó")
    db.delete(route)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _sample_recipient(db: Session, route: MailRoute | None) -> render.Recipient:
    row = None
    if route is not None:
        row = db.execute(engine.candidates_query(route, limit=1)).first()
    if row is None:
        return render.Recipient(
            email="contacto@ferreteriaejemplo.com.co",
            source_url="https://ferreteriaejemplo.com.co",
            country="CO",
            sector=(route.sector if route and route.sector != engine.UNKNOWN else None) or "ferreterias",
            level="A",
        )
    return render.Recipient(email=row.email, source_url=row.source_url, country=row.country, sector=row.sector, level=row.prospect_level)


def _pick_step(route: MailRoute, payload: PreviewIn) -> dict:
    if payload.step is not None:
        return payload.step.model_dump()
    steps = engine.steps_by_key(route)
    step = steps.get(payload.step_key or "") if payload.step_key else engine.first_step(route)
    if step is None:
        raise api_error(status.HTTP_400_BAD_REQUEST, "NO_STEP", "La ruta no tiene ese paso")
    return step


@router.post("/preview", response_model=PreviewOut)
def preview_draft(payload: PreviewIn, db: Session = Depends(get_db)) -> PreviewOut:
    """Vista previa de un paso de una ruta que aún no se ha guardado."""
    if payload.step is None:
        raise api_error(status.HTTP_400_BAD_REQUEST, "NO_STEP", "Falta el paso")
    recipient = _sample_recipient(db, None)
    rendered = render.render_step(
        payload.step.model_dump(), recipient, enrollment_id=0, route_id=0, physical_address=payload.physical_address or "",
        chat_links=payload.chat_links if payload.chat_links is not None else True,
        language=payload.language or "es",
    )
    return PreviewOut(subject=rendered.subject, html=rendered.html, text=rendered.text, sample_email=recipient.email)


@router.post("/routes/{route_id}/preview", response_model=PreviewOut)
def preview_route(route_id: int, payload: PreviewIn, db: Session = Depends(get_db)) -> PreviewOut:
    route = _get_route(db, route_id)
    step = _pick_step(route, payload)
    recipient = _sample_recipient(db, route)
    rendered = render.render_step(
        step, recipient, enrollment_id=0, route_id=route.id,
        physical_address=payload.physical_address if payload.physical_address is not None else route.physical_address,
        chat_links=payload.chat_links if payload.chat_links is not None else bool(route.chat_links),
        language=payload.language or route.language or "es",
    )
    return PreviewOut(subject=rendered.subject, html=rendered.html, text=rendered.text, sample_email=recipient.email)


@router.post("/routes/{route_id}/test")
def test_route(route_id: int, payload: RouteTestIn, db: Session = Depends(get_db)) -> dict:
    route = _get_route(db, route_id)
    step = _pick_step(route, payload)
    sender_id = payload.sender_id or next(iter(route.sender_ids or []), None)
    sender = db.get(MailSender, sender_id) if sender_id else db.scalars(select(MailSender).order_by(MailSender.id)).first()
    if sender is None:
        raise api_error(status.HTTP_400_BAD_REQUEST, "NO_SENDER", "Crea primero un buzón")
    address = payload.physical_address if payload.physical_address is not None else route.physical_address
    return _send_test(db, sender, step, payload.to, physical_address=address, route_id=route.id, route=route,
                      language=payload.language or route.language or "es")


def _send_test(db: Session, sender: MailSender, step: dict, to: str, *, physical_address: str, route_id: int,
               route: MailRoute | None = None, language: str = "es") -> dict:
    if not settings.public_base_url:
        raise api_error(status.HTTP_400_BAD_REQUEST, "NO_PUBLIC_URL", "Falta PUBLIC_BASE_URL: los enlaces del correo no funcionarían")
    recipient = _sample_recipient(db, route)
    recipient = render.Recipient(email=to, source_url=recipient.source_url, country=recipient.country, sector=recipient.sector, level=recipient.level)
    rendered = render.render_step(step, recipient, enrollment_id=0, route_id=route_id, physical_address=physical_address or "",
                                  chat_links=bool(route.chat_links) if route is not None else False, language=language)
    message = render.build_message(rendered, to=to, from_email=sender.from_email, from_name=sender.from_name, reply_to=sender.reply_to)
    tag = "[TEST]" if render.lang_of(language) == "en" else "[PRUEBA]"
    message.replace_header("Subject", f"{tag} {rendered.subject}")
    try:
        engine.transport(engine.smtp_config(sender), message)
    except SendError as exc:
        raise api_error(status.HTTP_502_BAD_GATEWAY, "SMTP_ERROR", f"El servidor de correo respondió: {exc}") from exc
    log.info("Correo de prueba enviado a %s desde el buzón «%s»", to, sender.name)
    return {"ok": True, "to": to, "subject": f"{tag} {rendered.subject}"}


@router.get("/routes/{route_id}/stats")
def route_stats(route_id: int, db: Session = Depends(get_db)) -> dict:
    route = _get_route(db, route_id)
    by_status = dict(
        db.execute(
            select(MailEnrollment.status, func.count(MailEnrollment.id)).where(MailEnrollment.route_id == route_id).group_by(MailEnrollment.status)
        ).all()
    )
    by_outcome = dict(
        db.execute(
            select(MailEnrollment.outcome, func.count(MailEnrollment.id))
            .where(MailEnrollment.route_id == route_id, MailEnrollment.outcome.is_not(None))
            .group_by(MailEnrollment.outcome)
        ).all()
    )
    events = db.execute(
        select(MailEvent.step_key, MailEvent.kind, MailEvent.detail, func.count(MailEvent.id))
        .where(MailEvent.route_id == route_id, MailEvent.kind.in_((EventKind.SENT, EventKind.CLICK, EventKind.NO_ACTION)))
        .group_by(MailEvent.step_key, MailEvent.kind, MailEvent.detail)
    ).all()
    steps: dict[str, dict] = {}
    for step in route.steps or []:
        steps[step["key"]] = {"key": step["key"], "name": step.get("name") or step["key"], "sent": 0, "no_action": 0, "clicks": {}}
    for step_key, kind, detail, count in events:
        bucket = steps.setdefault(step_key or "?", {"key": step_key, "name": step_key, "sent": 0, "no_action": 0, "clicks": {}})
        if kind == EventKind.SENT:
            bucket["sent"] += count
        elif kind == EventKind.NO_ACTION:
            bucket["no_action"] += count
        else:
            bucket["clicks"][detail or "?"] = bucket["clicks"].get(detail or "?", 0) + count
    return {
        "route_id": route_id,
        "pending_new": _pending(db, route),
        "by_status": by_status,
        "by_outcome": by_outcome,
        "steps": [{**s, "clicks": [{"label": k, "count": v} for k, v in s["clicks"].items()]} for s in steps.values()],
    }


# --------------------------------------------------------------------------- #
# Actividad e inscripciones
# --------------------------------------------------------------------------- #
@router.get("/events")
def list_events(
    route_id: int | None = None,
    kind: str | None = Query(None, max_length=16),
    q: str | None = Query(None, max_length=254),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
) -> dict:
    query = select(MailEvent)
    if route_id is not None:
        query = query.where(MailEvent.route_id == route_id)
    if kind:
        query = query.where(MailEvent.kind == kind)
    if q:
        query = query.where(MailEvent.email.ilike(f"%{q.strip().lower()}%"))
    total = int(db.scalar(select(func.count()).select_from(query.subquery())) or 0)
    rows = db.scalars(query.order_by(MailEvent.id.desc()).limit(limit).offset(offset)).all()
    return {
        "total": total,
        "items": [
            {
                "id": e.id, "enrollment_id": e.enrollment_id, "route_id": e.route_id, "sender_id": e.sender_id,
                "step_key": e.step_key, "email": e.email, "kind": e.kind, "detail": e.detail, "created_at": e.created_at,
            }
            for e in rows
        ],
    }


def _enrollment_query(route_id: int | None, status_: str | None, outcome: str | None, q: str | None):
    query = select(MailEnrollment)
    if route_id is not None:
        query = query.where(MailEnrollment.route_id == route_id)
    if status_:
        query = query.where(MailEnrollment.status == status_)
    if outcome:
        query = query.where(MailEnrollment.outcome == outcome)
    if q:
        query = query.where(MailEnrollment.email.ilike(f"%{q.strip().lower()}%"))
    return query


def _enrollment_dict(e: MailEnrollment, contact: Contact | None) -> dict:
    return {
        "id": e.id, "route_id": e.route_id, "email": e.email, "status": e.status, "step_key": e.step_key,
        "outcome": e.outcome, "steps_sent": e.steps_sent, "sender_id": e.sender_id,
        "next_action_at": e.next_action_at, "last_sent_at": e.last_sent_at, "created_at": e.created_at,
        "source_url": contact.source_url if contact else None,
        "country": contact.country if contact else None,
        "sector": contact.sector if contact else None,
        "prospect_level": contact.prospect_level if contact else None,
    }


@router.get("/enrollments")
def list_enrollments(
    route_id: int | None = None,
    status_: str | None = Query(None, alias="status", max_length=16),
    outcome: str | None = Query(None, max_length=20),
    q: str | None = Query(None, max_length=254),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
) -> dict:
    query = _enrollment_query(route_id, status_, outcome, q)
    total = int(db.scalar(select(func.count()).select_from(query.subquery())) or 0)
    rows = db.scalars(query.order_by(MailEnrollment.updated_at.desc(), MailEnrollment.id.desc()).limit(limit).offset(offset)).all()
    contacts = {c.id: c for c in db.scalars(select(Contact).where(Contact.id.in_([r.contact_id for r in rows if r.contact_id]))).all()}
    return {"total": total, "items": [_enrollment_dict(r, contacts.get(r.contact_id)) for r in rows]}


@router.get("/enrollments/export")
def export_enrollments(
    route_id: int | None = None,
    status_: str | None = Query(None, alias="status", max_length=16),
    outcome: str | None = Query(None, max_length=20),
    q: str | None = Query(None, max_length=254),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    query = _enrollment_query(route_id, status_, outcome, q).order_by(MailEnrollment.id)
    routes = {r.id: r.name for r in db.scalars(select(MailRoute)).all()}
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["correo", "ruta", "estado", "respuesta", "paso", "correos_enviados", "sitio", "pais", "sector", "nivel", "ultimo_envio", "inscrito"])
    for chunk_start in range(0, 10**9, 2000):
        rows = db.scalars(query.limit(2000).offset(chunk_start)).all()
        if not rows:
            break
        contacts = {c.id: c for c in db.scalars(select(Contact).where(Contact.id.in_([r.contact_id for r in rows if r.contact_id]))).all()}
        for r in rows:
            c = contacts.get(r.contact_id)
            writer.writerow([
                r.email, routes.get(r.route_id, r.route_id), r.status, r.outcome or "", r.step_key or "", r.steps_sent,
                c.source_url if c else "", c.country if c else "", SECTOR_LABELS.get(c.sector, c.sector) if c and c.sector else "",
                c.prospect_level if c else "", r.last_sent_at.isoformat() if r.last_sent_at else "", r.created_at.isoformat(),
            ])
    data = "﻿" + buffer.getvalue()
    name = f"envios-{outcome or status_ or 'todos'}-{datetime.now().strftime('%Y%m%d-%H%M')}.csv"
    return StreamingResponse(iter([data]), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.post("/enrollments/{enrollment_id}/mark")
def mark_enrollment(enrollment_id: int, payload: MarkIn, db: Session = Depends(get_db)) -> dict:
    """Respondió por correo o por teléfono: se guarda su respuesta y su ruta se detiene."""
    enrollment = db.get(MailEnrollment, enrollment_id)
    if enrollment is None:
        raise api_error(status.HTTP_404_NOT_FOUND, "NOT_FOUND", "Contacto no encontrado en las rutas")
    enrollment.outcome = payload.outcome
    now = engine.utcnow()
    if enrollment.status in EnrollmentStatus.OPEN:
        engine._finish(db, enrollment, now, f"Marcado a mano como «{payload.outcome}»")
    else:
        enrollment.updated_at = now
    db.commit()
    return {"ok": True, "status": enrollment.status, "outcome": enrollment.outcome}


# --------------------------------------------------------------------------- #
# Páginas públicas de los botones
# --------------------------------------------------------------------------- #
def destination_url(url: str, enrollment_id: int, route_id: int | None) -> str:
    """El enlace del botón con el código del contacto y las marcas de campaña (sin pisar las que traiga)."""
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    extra = {
        "ref": codes.make_ref(enrollment_id),
        "utm_source": "email",
        "utm_medium": "correo",
        "utm_campaign": f"ruta-{route_id}" if route_id else "correo",
    }
    for key, value in extra.items():
        query.setdefault(key, value)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


PAGE_TEXTS: dict[str, dict[str, str]] = {
    "es": {
        "invalid_title": "Enlace no válido",
        "invalid": "Este enlace no es válido o ya no está disponible.",
        "continue": "Continuar",
        "taking_you": "Te llevamos a",
        "confirm_title": "Confirma tu respuesta",
        "you_chose": "Elegiste:",
        "confirm": "Confirmar",
        "once": "Solo tienes que pulsar una vez.",
        "thanks_title": "¡Gracias!",
        "chat_now": "¿Prefieres hablar ya? Escríbenos por",
        "or": "o",
        "close": "Puedes cerrar esta página.",
    },
    "en": {
        "invalid_title": "Invalid link",
        "invalid": "This link isn't valid or is no longer available.",
        "continue": "Continue",
        "taking_you": "Taking you to",
        "confirm_title": "Confirm your answer",
        "you_chose": "You chose:",
        "confirm": "Confirm",
        "once": "You only need to click once.",
        "thanks_title": "Thank you!",
        "chat_now": "Would you rather talk now? Message us on",
        "or": "or",
        "close": "You can close this page.",
    },
}


def _route_language(route: MailRoute | None) -> str:
    return render.lang_of(route.language if route is not None else None)


def _page(title: str, body: str, *, status_code: int = 200, form_target: str | None = None,
          language: str = "es") -> HTMLResponse:
    document = f"""<!DOCTYPE html>
<html lang="{render.lang_of(language)}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>{html.escape(title)}</title>
<style>
body{{margin:0;min-height:100vh;display:grid;place-items:center;background:#f3f5f9;color:#1d2433;
font:16px/1.55 system-ui,-apple-system,"Segoe UI",sans-serif}}
main{{max-width:30rem;margin:1.5rem;padding:2rem;background:#fff;border-radius:14px;
box-shadow:0 1px 2px rgba(20,30,50,.08),0 8px 24px rgba(20,30,50,.06)}}
h1{{font-size:1.3rem;margin:0 0 .75rem}} p{{margin:.5rem 0}}
button{{margin-top:1rem;padding:.7rem 1.2rem;border:0;border-radius:9px;background:#1d4ed8;color:#fff;
font:inherit;font-weight:600;cursor:pointer}} button:focus-visible{{outline:3px solid #93c5fd;outline-offset:2px}}
small{{color:#5b6476}}
</style></head><body><main><h1>{html.escape(title)}</h1>{body}</main></body></html>"""
    return HTMLResponse(
        document,
        status_code=status_code,
        # El formulario de un botón con enlace redirige a ese sitio: el navegador lo exige en form-action
        headers={"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'"
                 + (f" {_origin(form_target)}" if form_target else "") + "; frame-ancestors 'none'"},
    )


def _invalid(language: str = "es") -> HTMLResponse:
    t = PAGE_TEXTS[render.lang_of(language)]
    return _page(t["invalid_title"], f"<p>{t['invalid']}</p>", status_code=404, language=language)


def _test_page(registered: bool) -> HTMLResponse:
    """Los correos de prueba no tienen ruta real: la página sale en los dos idiomas."""
    if registered:
        body = "<p>Correo de prueba: no se registró nada.</p><p lang=\"en\"><small>Test email: nothing was recorded.</small></p>"
    else:
        body = (
            "<p>Este botón venía de un <strong>correo de prueba</strong>: no registra nada.</p>"
            "<p><small>En un correo real, aquí la persona confirma su respuesta y la ruta sigue la rama del botón.</small></p>"
            "<p lang=\"en\"><small>Test email: this button doesn't record anything.</small></p>"
        )
    return _page("Correo de prueba · Test email", body)


@public_router.get("/r/{token}", response_class=HTMLResponse, include_in_schema=False)
def button_page(token: str, db: Session = Depends(get_db)) -> HTMLResponse:
    """Muestra un botón de confirmación: los antivirus que solo abren el enlace no cuentan como clic."""
    data = read_button_token(token)
    if data is None:
        return _invalid()
    enrollment_id, step_key, button_key = data
    if enrollment_id == 0:
        return _test_page(registered=False)
    enrollment = db.get(MailEnrollment, enrollment_id)
    route = db.get(MailRoute, enrollment.route_id) if enrollment else None
    language = _route_language(route)
    t = PAGE_TEXTS[language]
    _step, button = engine.find_button(route, step_key, button_key)
    if button is None:
        return _invalid(language)
    label = html.escape(button.get("label") or "")
    if button.get("url"):
        return _page(
            label or t["continue"],
            f'<p>{t["taking_you"]} <strong>{html.escape(urlsplit(button["url"]).netloc)}</strong>.</p>'
            f'<form method="post"><button type="submit">{t["continue"]}</button></form>',
            form_target=button["url"],
            language=language,
        )
    return _page(
        t["confirm_title"],
        f"<p>{t['you_chose']} <strong>{label}</strong></p>"
        f'<form method="post"><button type="submit">{t["confirm"]}</button></form>'
        f"<p><small>{t['once']}</small></p>",
        language=language,
    )


@public_router.post("/r/{token}", response_class=HTMLResponse, include_in_schema=False)
def button_confirm(token: str, db: Session = Depends(get_db)) -> HTMLResponse:
    data = read_button_token(token)
    if data is None:
        return _invalid()
    enrollment_id, step_key, button_key = data
    if enrollment_id == 0:
        return _test_page(registered=True)
    result = engine.register_click(db, enrollment_id, step_key, button_key)
    if not result.ok:
        return _invalid()
    if result.url:
        return RedirectResponse(destination_url(result.url, enrollment_id, result.route_id), status_code=status.HTTP_303_SEE_OTHER)
    language = _route_language(db.get(MailRoute, result.route_id) if result.route_id else None)
    t = PAGE_TEXTS[language]
    chats = codes.chat_links(enrollment_id, language) if result.outcome == "interested" else []
    chat_html = (
        f"<p>{t['chat_now']} "
        + f" {t['or']} ".join(f'<a href="{html.escape(url)}">{html.escape(label)}</a>' for label, url in chats)
        + ".</p>"
        if chats
        else ""
    )
    return _page(t["thanks_title"], f"<p>{html.escape(result.thanks)}</p>{chat_html}<p><small>{t['close']}</small></p>",
                 language=language)
