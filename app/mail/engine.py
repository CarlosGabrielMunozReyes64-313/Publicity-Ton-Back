"""Motor continuo de las rutas de envío.

Cada «tick» (MAIL_TICK_SECONDS, 15 s por defecto):
1. Aplica la regla «si no responde en N días» a los contactos que esperan.
2. Para cada buzón con cupo (límite diario en las últimas 24 h y pausa entre correos), envía UN
   correo: primero un paso pendiente de alguien que ya está en una ruta (seguimientos y respuestas
   a botones) y, si no hay, el primer paso a un contacto nuevo de la ruta de mayor prioridad.
3. Los contactos nuevos se toman en orden nivel A → B → C → D → sin nivel y, dentro de cada nivel,
   del más antiguo al más nuevo. Cada correo entra en una sola ruta, una sola vez.

Antes de cada envío se consulta la lista de exclusión. Nada sale si el interruptor general está
apagado, si falta PUBLIC_BASE_URL o si el enlace público de baja no está activo.

Protecciones: antes del primer correo se comprueba que el dominio recibe correo (MX); un buzón con
demasiados rebotes en 24 h se pausa (`check_bounce_rate`); y cada MAIL_IMAP_POLL_SECONDS el lector de
la bandeja (`app/mail/inbox.py`) detiene la ruta de quien contestó y registra rebotes y bajas.
"""

from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import case, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.core.logbus import get_logger
from app.core.normalizer import normalize_email
from app.core.optout import is_email_excluded
from app.database import SessionLocal, engine as db_engine, is_postgres, optout_session
from app.mail import render, smtp
from app.mail.models import (
    EnrollmentStatus,
    EventKind,
    MailEnrollment,
    MailEvent,
    MailRoute,
    MailSender,
    MailSettings,
)
from app.mail.sealing import unseal
from app.models import Contact

log = get_logger("mail")

LEVEL_ORDER = ("A", "B", "C", "D")
NO_LEVEL = "SIN"
SELECTABLE_LEVELS = (*LEVEL_ORDER, NO_LEVEL)  # «cliente», «red» y «X» nunca reciben prospección
UNKNOWN = "unknown"
MAX_SENDS_PER_CONTACT = 12  # tope de seguridad por si una ruta queda en bucle por clics
FAILURES_BEFORE_PAUSE = 3
PAUSE_MINUTES = 30
EMPTY_ROUTE_RECHECK = timedelta(minutes=5)
SKIPPED = "skipped"  # ya estaba en la lista de exclusión antes del primer correo
OUTCOME_ES = {"interested": "interesado", "not_interested": "no interesado", "other": "otra respuesta"}

# Se puede sustituir en las pruebas
transport = smtp.send_message

_PG_LOCK_KEY = 7_272_026_001  # un solo motor envía aunque Railway tenga dos contenedores un momento
_tick_lock = threading.Lock()


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------------- #
# Estado en memoria (para el panel)
# --------------------------------------------------------------------------- #
@dataclass
class EngineState:
    running: bool = False
    last_tick_at: datetime | None = None
    last_tick_sent: int = 0
    last_error: str | None = None
    empty_until: dict[tuple[int, str], datetime] = field(default_factory=dict)


state = EngineState()


# --------------------------------------------------------------------------- #
# Utilidades de rutas
# --------------------------------------------------------------------------- #
def get_settings_row(db: Session) -> MailSettings:
    row = db.get(MailSettings, 1)
    if row is None:
        row = MailSettings(id=1, enabled=False)
        db.add(row)
        db.commit()
    return row


def steps_by_key(route: MailRoute) -> dict[str, dict]:
    return {step.get("key"): step for step in (route.steps or []) if step.get("key")}


def first_step(route: MailRoute) -> dict | None:
    steps = route.steps or []
    return steps[0] if steps else None


def route_tz(route: MailRoute) -> ZoneInfo:
    try:
        return ZoneInfo(route.timezone or "America/Bogota")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("America/Bogota")


def in_window(route: MailRoute, now: datetime) -> bool:
    local = now.astimezone(route_tz(route))
    if route.weekdays_only and local.weekday() >= 5:
        return False
    start, end = int(route.start_hour), int(route.end_hour)
    if start == end:
        return True  # 24 h
    if start < end:
        return start <= local.hour < end
    return local.hour >= start or local.hour < end  # horario que cruza la medianoche


def route_problems(route: MailRoute) -> list[str]:
    problems = []
    if not route.steps:
        problems.append("no tiene pasos")
    if not (route.physical_address or "").strip():
        problems.append("falta la dirección física del pie (obligatoria por ley)")
    return problems


def route_sender_ids(route: MailRoute, usable_ids: list[int]) -> list[int]:
    chosen = [int(x) for x in (route.sender_ids or [])]
    return [sid for sid in usable_ids if not chosen or sid in chosen]


BLOCKING_CODES = {"no_public_url", "no_unsubscribe", "no_sender", "no_route"}


def engine_problems(db: Session) -> list[dict]:
    """Lo que impide enviar (level=error) o conviene revisar (level=warn)."""
    problems: list[dict] = []

    def add(code: str, level: str, message: str) -> None:
        problems.append({"code": code, "level": level, "message": message})

    if not settings.public_base_url:
        add("no_public_url", "error", "Falta PUBLIC_BASE_URL (dirección pública del backend): sin ella los botones y la baja no funcionan.")
    if not settings.optout_public_unsubscribe_enabled:
        add("no_unsubscribe", "error", "Activa OPTOUT_PUBLIC_UNSUBSCRIBE_ENABLED=true: todo correo debe llevar un enlace de baja que funcione.")
    senders = db.scalars(select(MailSender).where(MailSender.enabled.is_(True))).all()
    if not senders:
        add("no_sender", "error", "No hay ningún buzón activo.")
    for sender in senders:
        if sender.smtp_username and unseal(sender.smtp_password) is None:
            add("sender_password", "error", f"El buzón «{sender.name}» no tiene contraseña guardada (o hay que escribirla de nuevo).")
        if sender.paused_until and _aware(sender.paused_until) > utcnow():
            add("sender_paused", "warn", f"El buzón «{sender.name}» está en pausa por fallos: {sender.last_error or 'sin detalle'}")
    readers = [s for s in senders if s.imap_enabled]
    if senders and not readers:
        add("no_inbox", "warn", "Ningún buzón lee sus respuestas: si alguien contesta por correo, la ruta le seguirá escribiendo. Activa «Leer respuestas» en los buzones.")
    for sender in readers:
        if sender.imap_error:
            add("inbox_error", "warn", f"No se pudo leer la bandeja de «{sender.name}»: {sender.imap_error}")
        reply_to = normalize_email(sender.reply_to or "")
        if reply_to and reply_to != normalize_email(sender.from_email or ""):
            add("reply_to_elsewhere", "warn", f"Las respuestas a «{sender.name}» llegan a {reply_to}, que el sistema no lee: deja «Responder a» vacío para detectarlas.")
    routes = db.scalars(select(MailRoute).where(MailRoute.enabled.is_(True))).all()
    if not routes:
        add("no_route", "error", "No hay ninguna ruta activa.")
    for route in routes:
        for issue in route_problems(route):
            add("route_invalid", "error", f"La ruta «{route.name}» {issue}: no envía.")
        if not route.countries:
            add("route_all_countries", "warn", f"La ruta «{route.name}» envía a todos los países: revisa qué permite la ley de cada uno.")
    return problems


def blocking(problems: list[dict]) -> bool:
    return any(p["code"] in BLOCKING_CODES for p in problems)


def _event(db: Session, kind: str, enrollment: MailEnrollment | None = None, *, route_id: int | None = None,
           sender_id: int | None = None, step_key: str | None = None, email: str | None = None,
           detail: str | None = None, now: datetime | None = None, message_id: str | None = None) -> None:
    db.add(
        MailEvent(
            enrollment_id=enrollment.id if enrollment else None,
            route_id=route_id if route_id is not None else (enrollment.route_id if enrollment else None),
            sender_id=sender_id if sender_id is not None else (enrollment.sender_id if enrollment else None),
            step_key=step_key if step_key is not None else (enrollment.step_key if enrollment else None),
            email=email if email is not None else (enrollment.email if enrollment else None),
            kind=kind,
            detail=(detail or None) and detail[:2000],
            created_at=now or utcnow(),
            message_id=(message_id or None) and message_id[:255],
        )
    )


def sent_last_24h(db: Session, sender_id: int, now: datetime) -> int:
    return int(
        db.scalar(
            select(func.count(MailEvent.id)).where(
                MailEvent.sender_id == sender_id,
                MailEvent.kind == EventKind.SENT,
                MailEvent.created_at > now - timedelta(hours=24),
            )
        )
        or 0
    )


def sender_ready(db: Session, sender: MailSender, now: datetime) -> bool:
    if not sender.enabled:
        return False
    paused = _aware(sender.paused_until)
    if paused and paused > now:
        return False
    last = _aware(sender.last_sent_at)
    if last and (now - last).total_seconds() < max(1, int(sender.interval_seconds)):
        return False
    return sent_last_24h(db, sender.id, now) < max(0, int(sender.daily_limit))


def bounced_last_24h(db: Session, sender_id: int, now: datetime) -> int:
    return int(
        db.scalar(
            select(func.count(MailEvent.id)).where(
                MailEvent.sender_id == sender_id,
                MailEvent.kind == EventKind.BOUNCED,
                MailEvent.created_at > now - timedelta(hours=24),
            )
        )
        or 0
    )


def check_bounce_rate(db: Session, sender: MailSender, now: datetime) -> bool:
    """Freno: si el buzón rebota demasiado (lista sucia), se pausa 24 h antes de que los
    proveedores bloqueen el dominio. Devuelve True si lo pausó (el llamador hace commit)."""
    paused = _aware(sender.paused_until)
    if paused and paused > now:
        return False
    sent = sent_last_24h(db, sender.id, now)
    if sent < settings.mail_bounce_min_sample:
        return False
    bounced = bounced_last_24h(db, sender.id, now)
    rate = bounced / sent
    if rate <= settings.mail_max_bounce_rate:
        return False
    sender.paused_until = now + timedelta(hours=24)
    sender.last_error = (
        f"Pausado 24 h por rebotes: {rate:.0%} en las últimas 24 h ({bounced} de {sent}). "
        f"El tope es {settings.mail_max_bounce_rate:.0%}. Revisa la calidad de los contactos antes de reanudar."
    )[:500]
    log.error("Buzón «%s» pausado 24 h: %d rebotes de %d envíos (%.1f %%)", sender.name, bounced, sent, rate * 100)
    return True


# --------------------------------------------------------------------------- #
# ¿El dominio recibe correo? (registro MX)
# --------------------------------------------------------------------------- #
_MX_CACHE: dict[str, tuple[float, bool]] = {}
_MX_TTL_SECONDS = 24 * 3600
_MX_CACHE_MAX = 50_000


def _mx_lookup(domain: str) -> bool | None:
    """True = recibe correo · False = no (no existe, sin MX ni A, o «MX nulo») · None = no se supo."""
    try:
        import dns.exception
        import dns.resolver
    except ImportError:  # sin dnspython no se valida (no se bloquea a nadie)
        return None
    resolver = dns.resolver.Resolver()
    resolver.lifetime = 4.0
    try:
        answers = resolver.resolve(domain, "MX")
        return any(str(r.exchange).rstrip(".") for r in answers)  # «MX 0 .» = no recibe (RFC 7505)
    except dns.resolver.NXDOMAIN:
        return False
    except dns.resolver.NoAnswer:
        for kind in ("A", "AAAA"):  # sin MX vale la dirección del propio dominio (RFC 5321)
            try:
                resolver.resolve(domain, kind)
                return True
            except dns.resolver.NoAnswer:
                continue
            except dns.resolver.NXDOMAIN:
                return False
            except dns.exception.DNSException:
                return None
        return False
    except dns.exception.DNSException:
        return None


def domain_accepts_mail(domain: str) -> bool:
    """Si no se puede saber (DNS caído, sin dnspython), deja pasar: el rebote lo atrapará."""
    if not settings.mail_verify_mx or not domain:
        return True
    domain = domain.lower().strip(".")
    hit = _MX_CACHE.get(domain)
    if hit and time.monotonic() - hit[0] < _MX_TTL_SECONDS:
        return hit[1]
    result = _mx_lookup(domain)
    if result is None:
        return True
    if len(_MX_CACHE) >= _MX_CACHE_MAX:
        _MX_CACHE.clear()
    _MX_CACHE[domain] = (time.monotonic(), result)
    return result


def smtp_config(sender: MailSender) -> smtp.SmtpConfig:
    return smtp.SmtpConfig(
        host=sender.smtp_host,
        port=int(sender.smtp_port),
        security=sender.smtp_security,
        username=sender.smtp_username or None,
        password=unseal(sender.smtp_password),
    )


# --------------------------------------------------------------------------- #
# Selección de contactos nuevos
# --------------------------------------------------------------------------- #
def candidates_query(route: MailRoute, limit: int = 25):
    level_rank = case(
        *[(Contact.prospect_level == level, index) for index, level in enumerate(LEVEL_ORDER)],
        else_=len(LEVEL_ORDER),
    )
    query = (
        select(
            Contact.id,
            Contact.email,
            Contact.source_url,
            Contact.country,
            Contact.sector,
            Contact.prospect_level,
        )
        .outerjoin(MailEnrollment, MailEnrollment.email == Contact.email)
        .where(Contact.email.is_not(None), Contact.suppressed_at.is_(None), MailEnrollment.id.is_(None))
    )
    query = query.where(*contact_filters(route))
    return query.order_by(level_rank, Contact.id).limit(limit)


def contact_filters(route: MailRoute) -> list:
    filters = []
    if route.sector == UNKNOWN:
        filters.append(Contact.sector.is_(None))
    elif route.sector:
        filters.append(Contact.sector == route.sector)
    countries = [c for c in (route.countries or []) if c]
    if countries:
        known = [c for c in countries if c != UNKNOWN]
        clauses = []
        if known:
            clauses.append(Contact.country.in_(known))
        if UNKNOWN in countries:
            clauses.append(Contact.country.is_(None))
        filters.append(clauses[0] if len(clauses) == 1 else (clauses[0] | clauses[1]))
    levels = [lv for lv in (route.levels or list(SELECTABLE_LEVELS)) if lv in SELECTABLE_LEVELS]
    named = [lv for lv in levels if lv != NO_LEVEL]
    level_clauses = []
    if named:
        level_clauses.append(Contact.prospect_level.in_(named))
    if NO_LEVEL in levels:
        level_clauses.append(Contact.prospect_level.is_(None))
    if not level_clauses:
        filters.append(Contact.id < 0)  # ningún nivel elegido: nadie
    else:
        filters.append(level_clauses[0] if len(level_clauses) == 1 else (level_clauses[0] | level_clauses[1]))
    return filters


def count_pending(db: Session, route: MailRoute) -> int:
    """Correos distintos que la ruta aún no ha tocado."""
    query = (
        select(func.count(func.distinct(Contact.email)))
        .outerjoin(MailEnrollment, MailEnrollment.email == Contact.email)
        .where(Contact.email.is_not(None), Contact.suppressed_at.is_(None), MailEnrollment.id.is_(None))
        .where(*contact_filters(route))
    )
    return int(db.scalar(query) or 0)


@dataclass
class Job:
    enrollment: MailEnrollment
    route: MailRoute
    step: dict
    recipient: render.Recipient


def _recipient_for(db: Session, enrollment: MailEnrollment) -> render.Recipient:
    contact = db.get(Contact, enrollment.contact_id) if enrollment.contact_id else None
    if contact is None:
        contact = db.scalars(select(Contact).where(Contact.email == enrollment.email).order_by(Contact.id).limit(1)).first()
    if contact is None:
        return render.Recipient(email=enrollment.email)
    return render.Recipient(
        email=enrollment.email,
        source_url=contact.source_url,
        country=contact.country,
        sector=contact.sector,
        level=contact.prospect_level,
    )


def _enroll_new(db: Session, route: MailRoute, sender: MailSender, now: datetime) -> Job | None:
    step = first_step(route)
    if step is None:
        return None
    cache_key = (route.id, str(route.updated_at))
    until = state.empty_until.get(cache_key)
    if until and until > now:
        return None
    rows = db.execute(candidates_query(route)).all()
    if not rows:
        state.empty_until[cache_key] = now + EMPTY_ROUTE_RECHECK
        return None
    seen: set[str] = set()
    with optout_session() as odb:
        for row in rows:
            email = normalize_email(row.email)
            if not email or email in seen:
                continue
            seen.add(email)
            excluded = is_email_excluded(email, odb)
            domain = email.rsplit("@", 1)[-1]
            no_mail = not excluded and not domain_accepts_mail(domain)
            enrollment = MailEnrollment(
                route_id=route.id,
                email=email,
                contact_id=row.id,
                sender_id=None if no_mail else sender.id,  # no cuenta para el freno de rebotes del buzón
                step_key=step.get("key"),
                status=SKIPPED if excluded else (EnrollmentStatus.BOUNCED if no_mail else EnrollmentStatus.ACTIVE),
                next_action_at=None if (excluded or no_mail) else now,
                created_at=now,
                updated_at=now,
            )
            db.add(enrollment)
            try:
                db.flush()
            except IntegrityError:
                db.rollback()  # otro proceso lo inscribió primero
                continue
            if excluded:
                _event(db, EventKind.UNSUBSCRIBED, enrollment, detail="Ya estaba en la lista de exclusión: no se le escribe", now=now)
                db.commit()
                continue
            if no_mail:
                _event(db, EventKind.BOUNCED, enrollment, detail=f"El dominio {domain} no recibe correo (sin registro MX): no se le escribe", now=now)
                db.commit()
                continue
            recipient = render.Recipient(
                email=email,
                source_url=row.source_url,
                country=row.country,
                sector=row.sector,
                level=row.prospect_level,
            )
            return Job(enrollment=enrollment, route=route, step=step, recipient=recipient)
    db.commit()
    return None


def _next_followup(db: Session, sender: MailSender, usable_ids: list[int], routes: dict[int, MailRoute],
                   now: datetime) -> Job | None:
    """Paso pendiente de alguien que ya está en una ruta (mismo buzón, o huérfano de un buzón apagado)."""
    owners = [sender.id]
    query = (
        select(MailEnrollment)
        .where(MailEnrollment.status == EnrollmentStatus.ACTIVE, MailEnrollment.next_action_at <= now)
        .where(
            (MailEnrollment.sender_id.in_(owners))
            | MailEnrollment.sender_id.is_(None)
            | MailEnrollment.sender_id.not_in(usable_ids or [-1])
        )
        .order_by(MailEnrollment.next_action_at, MailEnrollment.id)
        .limit(50)
    )
    for enrollment in db.scalars(query):
        route = routes.get(enrollment.route_id)
        if route is None or not in_window(route, now) or route_problems(route):
            continue
        if sender.id not in route_sender_ids(route, usable_ids):
            continue
        step = steps_by_key(route).get(enrollment.step_key or "")
        if step is None:
            _finish(db, enrollment, now, "El paso ya no existe en la ruta")
            continue
        if enrollment.steps_sent >= MAX_SENDS_PER_CONTACT:
            _finish(db, enrollment, now, f"Tope de {MAX_SENDS_PER_CONTACT} correos por contacto")
            continue
        enrollment.sender_id = sender.id
        return Job(enrollment=enrollment, route=route, step=step, recipient=_recipient_for(db, enrollment))
    db.commit()
    return None


# --------------------------------------------------------------------------- #
# Transiciones
# --------------------------------------------------------------------------- #
def _finish(db: Session, enrollment: MailEnrollment, now: datetime, detail: str) -> None:
    enrollment.status = EnrollmentStatus.FINISHED
    enrollment.next_action_at = None
    enrollment.updated_at = now
    _event(db, EventKind.FINISHED, enrollment, detail=detail, now=now)


def _go_to(db: Session, enrollment: MailEnrollment, route: MailRoute | None, next_key: str | None,
           now: datetime, reason: str) -> None:
    """Pasa al paso `next_key` (se enviará en el próximo tick) o termina la ruta."""
    if route is not None and next_key and next_key in steps_by_key(route):
        enrollment.status = EnrollmentStatus.ACTIVE
        enrollment.step_key = next_key
        enrollment.next_action_at = now
        enrollment.updated_at = now
    else:
        _finish(db, enrollment, now, reason)


def apply_no_action(db: Session, now: datetime, routes: dict[int, MailRoute]) -> int:
    """Contactos cuyo plazo de espera venció sin clic: siguen la rama «si no responde» o terminan."""
    due = db.scalars(
        select(MailEnrollment)
        .where(MailEnrollment.status == EnrollmentStatus.WAITING, MailEnrollment.next_action_at <= now)
        .order_by(MailEnrollment.next_action_at)
        .limit(500)
    ).all()
    moved = 0
    for enrollment in due:
        route = routes.get(enrollment.route_id)
        if route is not None and not route.enabled:
            continue  # ruta pausada: se congela
        step = steps_by_key(route).get(enrollment.step_key or "") if route else None
        next_key = (step or {}).get("no_action_next")
        _event(db, EventKind.NO_ACTION, enrollment, detail=f"Sin clic en {(step or {}).get('wait_days', '?')} día(s)", now=now)
        _go_to(db, enrollment, route, next_key, now, "Sin respuesta: la ruta termina")
        moved += 1
    if moved:
        db.commit()
    return moved


def after_sent(db: Session, enrollment: MailEnrollment, step: dict, now: datetime) -> None:
    enrollment.last_sent_at = now
    enrollment.steps_sent = (enrollment.steps_sent or 0) + 1
    enrollment.step_key = step.get("key")
    enrollment.updated_at = now
    has_buttons = any((b.get("label") or "").strip() for b in step.get("buttons") or [])
    if has_buttons or step.get("no_action_next"):
        enrollment.status = EnrollmentStatus.WAITING
        enrollment.next_action_at = now + timedelta(days=max(0, float(step.get("wait_days") or 0)))
    else:
        _finish(db, enrollment, now, "Último paso enviado")


def deliver(db: Session, sender: MailSender, job: Job, now: datetime) -> str:
    """Envía el paso del trabajo. Devuelve sent | bounced | unsubscribed | error."""
    enrollment, route, step = job.enrollment, job.route, job.step
    with optout_session() as odb:
        if is_email_excluded(enrollment.email, odb):
            enrollment.status = EnrollmentStatus.UNSUBSCRIBED
            enrollment.next_action_at = None
            _event(db, EventKind.UNSUBSCRIBED, enrollment, detail="Está en la lista de exclusión: se detiene", now=now)
            db.commit()
            return "unsubscribed"
    rendered = render.render_step(
        step, job.recipient, enrollment_id=enrollment.id, route_id=route.id, physical_address=route.physical_address,
        chat_links=bool(route.chat_links), language=route.language or "es",
    )
    message = render.build_message(
        rendered, to=enrollment.email, from_email=sender.from_email, from_name=sender.from_name, reply_to=sender.reply_to
    )
    try:
        transport(smtp_config(sender), message)
    except smtp.RecipientRejected as exc:
        enrollment.status = EnrollmentStatus.BOUNCED
        enrollment.next_action_at = None
        enrollment.updated_at = now
        _event(db, EventKind.BOUNCED, enrollment, sender_id=sender.id, detail=str(exc), now=now)
        sender.last_sent_at = now
        db.flush()
        check_bounce_rate(db, sender, now)
        db.commit()
        log.warning("Rebote de %s (ruta «%s»): %s", enrollment.email, route.name, exc)
        return "bounced"
    except smtp.SendError as exc:
        sender.consecutive_failures = (sender.consecutive_failures or 0) + 1
        sender.last_error = str(exc)[:500]
        sender.last_sent_at = now  # respeta la pausa antes de reintentar
        if sender.consecutive_failures >= FAILURES_BEFORE_PAUSE:
            sender.paused_until = now + timedelta(minutes=PAUSE_MINUTES)
            log.error("Buzón «%s» en pausa %d min tras %d fallos: %s", sender.name, PAUSE_MINUTES, sender.consecutive_failures, exc)
        else:
            log.warning("Fallo del buzón «%s» (%d/%d): %s", sender.name, sender.consecutive_failures, FAILURES_BEFORE_PAUSE, exc)
        enrollment.status = EnrollmentStatus.ACTIVE
        enrollment.next_action_at = now + timedelta(minutes=5)
        _event(db, EventKind.ERROR, enrollment, sender_id=sender.id, detail=str(exc), now=now)
        db.commit()
        return "error"
    sender.last_sent_at = now
    sender.consecutive_failures = 0
    sender.paused_until = None
    sender.last_error = None
    _event(db, EventKind.SENT, enrollment, sender_id=sender.id, step_key=step.get("key"), detail=rendered.subject, now=now,
           message_id=str(message["Message-ID"] or "") or None)
    after_sent(db, enrollment, step, now)
    db.commit()
    log.info("Enviado «%s» a %s (ruta «%s», paso %s, buzón «%s»)", rendered.subject, enrollment.email, route.name, step.get("key"), sender.name)
    return "sent"


# --------------------------------------------------------------------------- #
# Clics en los botones
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class ClickResult:
    ok: bool
    thanks: str
    label: str
    outcome: str | None = None
    url: str | None = None  # el botón lleva a una página o calendario
    route_id: int | None = None


def find_button(route: MailRoute | None, step_key: str, button_key: str) -> tuple[dict | None, dict | None]:
    if route is None:
        return None, None
    step = steps_by_key(route).get(step_key)
    if step is None:
        return None, None
    for button in step.get("buttons") or []:
        if button.get("key") == button_key:
            return step, button
    return step, None


def register_click(db: Session, enrollment_id: int, step_key: str, button_key: str, now: datetime | None = None) -> ClickResult:
    """Registra la respuesta (una vez por paso) y aplica la rama del botón."""
    now = now or utcnow()
    enrollment = db.get(MailEnrollment, enrollment_id)
    if enrollment is None:
        return ClickResult(False, "", "")
    route = db.get(MailRoute, enrollment.route_id)
    _step, button = find_button(route, step_key, button_key)
    if button is None:
        return ClickResult(False, "", "")
    label = button.get("label") or ""
    default_thanks = "Thanks for your answer!" if (route.language or "es") == "en" else "¡Gracias por tu respuesta!"
    thanks = (button.get("thanks") or "").strip() or default_thanks
    already = db.scalar(
        select(MailEvent.id).where(
            MailEvent.enrollment_id == enrollment.id, MailEvent.kind == EventKind.CLICK, MailEvent.step_key == step_key
        ).limit(1)
    )
    if already:
        return ClickResult(True, thanks, label, button.get("outcome"), button.get("url") or None, enrollment.route_id)
    outcome = button.get("outcome") or "other"
    _event(db, EventKind.CLICK, enrollment, step_key=step_key, detail=f"{label} ({OUTCOME_ES.get(outcome, outcome)})", now=now)
    enrollment.outcome = outcome
    enrollment.updated_at = now
    can_branch = (
        enrollment.step_key == step_key
        and enrollment.status in (EnrollmentStatus.WAITING, EnrollmentStatus.FINISHED)
    )
    if can_branch:
        _go_to(db, enrollment, route, button.get("next"), now, f"Respondió «{label}»: la ruta termina")
    db.commit()
    log.info("Clic de %s en «%s» (ruta %s, paso %s)", enrollment.email, label, enrollment.route_id, step_key)
    return ClickResult(True, thanks, label, button.get("outcome"), button.get("url") or None, enrollment.route_id)


def on_unsubscribe(email: str) -> None:
    """La persona se dio de baja: su ruta se detiene ya (el motor también lo comprueba antes de enviar)."""
    normalized = normalize_email(email)
    if not normalized:
        return
    with SessionLocal() as db:
        enrollment = db.scalars(select(MailEnrollment).where(MailEnrollment.email == normalized)).first()
        if enrollment is None or enrollment.status in (EnrollmentStatus.UNSUBSCRIBED, SKIPPED):
            return
        enrollment.status = EnrollmentStatus.UNSUBSCRIBED
        enrollment.next_action_at = None
        _event(db, EventKind.UNSUBSCRIBED, enrollment, detail="Se dio de baja desde el enlace del correo")
        db.commit()


# --------------------------------------------------------------------------- #
# Tick
# --------------------------------------------------------------------------- #
class _PgLock:
    """Cerrojo de Postgres por tick: con dos contenedores a la vez, solo uno envía."""

    def __init__(self) -> None:
        self.conn = None

    def acquire(self) -> bool:
        if not is_postgres():
            return True
        self.conn = db_engine.connect()
        got = bool(self.conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": _PG_LOCK_KEY}).scalar())
        if not got:
            self.conn.close()
            self.conn = None
        return got

    def release(self) -> None:
        if self.conn is not None:
            try:
                self.conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": _PG_LOCK_KEY})
                self.conn.commit()
            finally:
                self.conn.close()
                self.conn = None


def run_once(now: datetime | None = None, *, force: bool = False) -> dict:
    """Un tick completo. `force=True` ignora el interruptor general (pruebas)."""
    now = now or utcnow()
    summary = {"sent": 0, "bounced": 0, "errors": 0, "unsubscribed": 0, "no_action": 0, "skipped_reason": None}
    if not _tick_lock.acquire(blocking=False):
        summary["skipped_reason"] = "busy"
        return summary
    lock = _PgLock()
    try:
        if not lock.acquire():
            summary["skipped_reason"] = "other-instance"
            return summary
        with SessionLocal() as db:
            config = get_settings_row(db)
            if not (config.enabled or force):
                summary["skipped_reason"] = "disabled"
                return summary
            problems = engine_problems(db)
            if blocking(problems):
                summary["skipped_reason"] = "problems"
                return summary
            all_routes = {r.id: r for r in db.scalars(select(MailRoute)).all()}
            summary["no_action"] = apply_no_action(db, now, all_routes)
            senders = db.scalars(select(MailSender).where(MailSender.enabled.is_(True)).order_by(MailSender.id)).all()
            usable_ids = [s.id for s in senders]
            active_routes = {rid: r for rid, r in all_routes.items() if r.enabled and not route_problems(r)}
            ordered = sorted(active_routes.values(), key=lambda r: (r.priority, r.id))
            for sender in senders:
                if not sender_ready(db, sender, now):
                    continue
                job = _next_followup(db, sender, usable_ids, active_routes, now)
                if job is None:
                    for route in ordered:
                        if not in_window(route, now) or sender.id not in route_sender_ids(route, usable_ids):
                            continue
                        job = _enroll_new(db, route, sender, now)
                        if job is not None:
                            break
                if job is None:
                    continue
                result = deliver(db, sender, job, now)
                key = {"sent": "sent", "bounced": "bounced", "error": "errors", "unsubscribed": "unsubscribed"}[result]
                summary[key] += 1
        state.last_error = None
        return summary
    except Exception as exc:  # noqa: BLE001 - el motor no debe caerse
        state.last_error = f"{exc.__class__.__name__}: {exc}"[:500]
        log.exception("Error en el motor de envíos")
        summary["skipped_reason"] = "exception"
        return summary
    finally:
        lock.release()
        state.last_tick_at = now
        state.last_tick_sent = summary["sent"]
        _tick_lock.release()


# --------------------------------------------------------------------------- #
# Bucle en segundo plano (lifespan)
# --------------------------------------------------------------------------- #
_task: asyncio.Task | None = None


async def _loop(interval: float) -> None:
    from app.mail import inbox  # aquí para evitar la importación circular

    state.running = True
    log.info("Motor de envíos iniciado (revisa cada %.0f s; el interruptor del panel decide si envía)", interval)
    last_poll = 0.0
    try:
        while True:
            started = time.monotonic()
            await asyncio.to_thread(run_once)
            if time.monotonic() - last_poll >= settings.mail_imap_poll_seconds:
                last_poll = time.monotonic()
                await asyncio.to_thread(inbox.poll_all)  # respuestas, bajas y rebotes (aunque el envío esté apagado)
            await asyncio.sleep(max(1.0, interval - (time.monotonic() - started)))
    except asyncio.CancelledError:
        pass
    finally:
        state.running = False


def start() -> None:
    global _task
    if _task is None or _task.done():
        _task = asyncio.get_running_loop().create_task(_loop(float(settings.mail_tick_seconds)))


async def stop() -> None:
    global _task
    if _task is not None:
        _task.cancel()
        try:
            await _task
        except asyncio.CancelledError:
            pass
        _task = None
