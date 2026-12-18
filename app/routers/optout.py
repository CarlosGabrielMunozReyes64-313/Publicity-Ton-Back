"""Lista global de exclusión publicitaria (bloque 2).

Hoy la página aún no envía correos publicitarios, pero todo queda listo:
- Registro manual/importado desde el panel y recepción de bajas desde sistemas externos.
- Consulta `is_email_excluded` (GET /check y POST /check-batch) para filtrar cualquier envío.
- Enlace público de baja firmado (GET/POST /unsubscribe) que se activa con
  OPTOUT_PUBLIC_UNSUBSCRIBE_ENABLED=true cuando existan las campañas.
"""

from __future__ import annotations

import html
import math
import uuid
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, Query, Request, Response, UploadFile, status
from fastapi.responses import HTMLResponse
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.config import settings
from app.constants import OptoutSource
from app.core.errors import api_error
from app.core.logbus import get_logger
from app.core.nit import NitError
from app.core.optout import (
    check_emails,
    clean_decline_reason,
    clean_optout_nit,
    find_exclusion,
    import_exclusions,
    parse_optout_csv,
    register_exclusion,
    resync_marketing_status,
)
from app.crm import audit
from app.crm.audit import Actor
from app.crm.flags import resync_flags
from app.crm.suppression import full_index, invalidate_cache
from app.core.normalizer import normalize_email
from app.core.tokens import create_unsubscribe_token, read_unsubscribe_token
from app.database import get_db, get_optout_db, triggers_link_blocks
from app.models import AppUser
from app.models_optout import ExcludedContact
from app.schemas.optout import (
    CheckBatchIn,
    CheckBatchOut,
    CheckOut,
    ExclusionCreate,
    ExclusionOut,
    ExclusionPage,
    ExclusionResult,
    ImportIn,
    ImportOut,
    ResyncOut,
    UnsubscribeLinkIn,
    UnsubscribeLinkOut,
    WebhookExclusionBatch,
    WebhookExclusionIn,
)
from app.security import (
    Principal,
    require_approved_admin,
    require_operator,
    require_user_or_webhook_key,
    require_viewer,
    require_webhook_key,
)

router = APIRouter(prefix="/api/optout", tags=["optout (lista de exclusión)"])
log = get_logger("optout")


def _result(result) -> ExclusionResult:  # type: ignore[no-untyped-def]
    return ExclusionResult(
        exclusion=ExclusionOut.model_validate(result.exclusion),
        created=result.created,
        contacts_affected=result.contacts_affected,
        scraped_contacts_flagged=result.scraped_contacts_flagged,
    )


def resync_scraped_contacts(db: Session, odb: Session) -> tuple[int, int]:
    """Re-aplica la lista completa a los contactos recolectados (marca y desmarca)."""
    invalidate_cache()
    return resync_flags(db, full_index(odb, db))


# --------------------------------------------------------------------------- #
# Panel (usuarios aprobados)
# --------------------------------------------------------------------------- #
@router.get("", response_model=ExclusionPage, summary="Listar correos excluidos")
def list_exclusions(
    q: str | None = Query(None, max_length=254, description="Busca por correo, NIT o campaña"),
    source: OptoutSource | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=500),
    _user: AppUser = Depends(require_viewer),
    odb: Session = Depends(get_optout_db),
) -> ExclusionPage:
    stmt = select(ExcludedContact)
    if q and q.strip():
        like = f"%{q.strip().lower()}%"
        stmt = stmt.where(
            or_(
                ExcludedContact.email.like(like),
                ExcludedContact.nit.like(f"%{q.strip().upper().replace('.', '')}%"),
                func.lower(ExcludedContact.campaign_ref).like(like),
            )
        )
    if source:
        stmt = stmt.where(ExcludedContact.source == source)
    total = odb.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = odb.scalars(
        stmt.order_by(ExcludedContact.declined_at.desc(), ExcludedContact.id)
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    return ExclusionPage(
        items=[ExclusionOut.model_validate(row) for row in rows],
        total=total,
        page=page,
        page_size=page_size,
        pages=max(1, math.ceil(total / page_size)),
    )


@router.post(
    "",
    response_model=ExclusionResult,
    status_code=status.HTTP_201_CREATED,
    summary="Registrar un correo excluido (201 nuevo · 200 si ya estaba)",
)
def create_exclusion(
    payload: ExclusionCreate,
    response: Response,
    user: AppUser = Depends(require_operator),
    db: Session = Depends(get_db),
    odb: Session = Depends(get_optout_db),
) -> ExclusionResult:
    try:
        result = register_exclusion(
            odb,
            db,
            email=payload.email,
            nit=payload.nit,
            reason=payload.reason,
            source=OptoutSource(payload.source),
            campaign_ref=payload.campaign_ref,
            declined_at=payload.declined_at,
            notes=payload.notes,
            registered_by=user.id,
            phone=payload.phone,
            decline_reason=payload.decline_reason.value if payload.decline_reason else None,
            actor=Actor.user(user),
        )
    except ValueError as exc:
        raise api_error(422, "INVALID_EXCLUSION", str(exc)) from exc
    if not result.created:
        response.status_code = status.HTTP_200_OK
    return _result(result)


@router.post("/import", response_model=ImportOut, summary="Importar lista de excluidos (JSON)")
def import_json(
    payload: ImportIn,
    admin: AppUser = Depends(require_approved_admin),
    db: Session = Depends(get_db),
    odb: Session = Depends(get_optout_db),
) -> ImportOut:
    if len(payload.items) > settings.max_optout_import_rows:
        raise api_error(413, "TOO_MANY_ROWS", f"Máximo {settings.max_optout_import_rows} filas por importación")
    summary = import_exclusions(
        odb, db, payload.items, source=OptoutSource.IMPORT, registered_by=admin.id, actor=Actor.user(admin)
    )
    return ImportOut(**summary.__dict__)


@router.post(
    "/import/csv",
    response_model=ImportOut,
    summary="Importar lista de excluidos (archivo CSV con encabezado email/correo, nit, motivo...)",
)
async def import_csv(
    file: UploadFile = File(..., description="CSV separado por coma o punto y coma, en UTF-8"),
    admin: AppUser = Depends(require_approved_admin),
    db: Session = Depends(get_db),
    odb: Session = Depends(get_optout_db),
) -> ImportOut:
    raw = await file.read()
    if len(raw) > 20 * 1024 * 1024:
        raise api_error(413, "FILE_TOO_LARGE", "El archivo supera 20 MB")
    try:
        content = raw.decode("utf-8")
    except UnicodeDecodeError:
        content = raw.decode("latin-1")  # Excel en Windows suele guardar en ANSI
    rows = parse_optout_csv(content)
    if not rows:
        raise api_error(422, "EMPTY_FILE", "El archivo no tiene filas con correos")
    if len(rows) > settings.max_optout_import_rows:
        raise api_error(413, "TOO_MANY_ROWS", f"Máximo {settings.max_optout_import_rows} filas por importación")
    summary = import_exclusions(
        odb, db, rows, source=OptoutSource.IMPORT, registered_by=admin.id, actor=Actor.user(admin)
    )
    return ImportOut(**summary.__dict__)


@router.get("/check", response_model=CheckOut, summary="is_email_excluded: ¿este correo (o NIT) declinó?")
def check_exclusion(
    email: str = Query(..., max_length=320),
    nit: str | None = Query(None, max_length=24, description="Opcional: también bloquea si la empresa declinó"),
    _principal: Principal = Depends(require_user_or_webhook_key),
    odb: Session = Depends(get_optout_db),
) -> CheckOut:
    normalized = normalize_email(email)
    try:
        clean_nit = clean_optout_nit(nit)
    except NitError as exc:
        raise api_error(422, "NIT_INVALID", str(exc)) from exc
    exclusion = find_exclusion(odb, normalized, clean_nit)
    if exclusion is None:
        return CheckOut(email=normalized, nit=clean_nit, excluded=False)
    return CheckOut(
        email=normalized,
        nit=clean_nit,
        excluded=True,
        matched_by="email" if exclusion.email == normalized else "nit",
        declined_at=exclusion.declined_at,
        source=exclusion.source,
    )


@router.post("/check-batch", response_model=CheckBatchOut, summary="Filtrar una lista de correos antes de un envío")
def check_batch(
    payload: CheckBatchIn,
    _principal: Principal = Depends(require_user_or_webhook_key),
    odb: Session = Depends(get_optout_db),
) -> CheckBatchOut:
    result = check_emails(odb, payload.emails)
    return CheckBatchOut(sendable=result.sendable, excluded=result.excluded, invalid=result.invalid)


@router.delete(
    "/{exclusion_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Retirar una exclusión (solo admin, con motivo obligatorio)",
)
def delete_exclusion(
    exclusion_id: uuid.UUID,
    reason: str = Query(..., min_length=5, max_length=500, description="Por qué se retira (queda en el log)"),
    admin: AppUser = Depends(require_approved_admin),
    db: Session = Depends(get_db),
    odb: Session = Depends(get_optout_db),
) -> Response:
    row = odb.get(ExcludedContact, exclusion_id)
    if row is None:
        raise api_error(status.HTTP_404_NOT_FOUND, "EXCLUSION_NOT_FOUND", "Registro de exclusión no encontrado")
    snapshot = {
        "email": row.email, "nit": row.nit, "phone": row.phone, "source": row.source.value,
        "declined_at": row.declined_at, "decline_reason": row.decline_reason, "campaign_ref": row.campaign_ref,
    }
    email = row.email
    odb.delete(row)
    odb.commit()
    # Los contactos empresariales siguen 'unsubscribed': reactivarlos es una decisión explícita
    # (PATCH del contacto). Los contactos recolectados se re-sincronizan con la lista actual.
    _flagged, cleared = resync_scraped_contacts(db, odb)
    log.warning("Exclusión retirada por %s: %s · motivo: %s", admin.email, email, reason.strip())
    audit.record_now(
        "suppression.delete",
        actor=Actor.user(admin),
        entity_type="suppression",
        entity_id=exclusion_id,
        summary=f"Baja retirada: {email} · motivo: {reason.strip()}"[:500],
        details={**snapshot, "withdraw_reason": reason.strip(), "scraped_contacts_cleared": cleared},
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/resync", response_model=ResyncOut, summary="Re-aplicar toda la lista a los contactos empresariales")
def resync(
    admin: AppUser = Depends(require_approved_admin),
    db: Session = Depends(get_db),
    odb: Session = Depends(get_optout_db),
) -> ResyncOut:
    changed = resync_marketing_status(db, odb)
    flagged, cleared = resync_scraped_contacts(db, odb)
    audit.record_now(
        "suppression.resync",
        actor=Actor.user(admin),
        summary=f"Re-sincronización: {changed} contacto(s) empresariales y {flagged} recolectado(s) marcados",
        details={"company_contacts_marked": changed, "scraped_flagged": flagged, "scraped_cleared": cleared},
    )
    return ResyncOut(
        contacts_marked=changed,
        mode="database_triggers" if triggers_link_blocks() else "application",
        scraped_contacts_flagged=flagged,
        scraped_contacts_cleared=cleared,
    )


# --------------------------------------------------------------------------- #
# Sistemas externos (n8n, proveedor de correo...) con la X-API-Key del webhook
# --------------------------------------------------------------------------- #
@router.post(
    "/webhook",
    response_model=ImportOut,
    summary="Recibir bajas desde n8n / proveedor de correo (cabecera X-API-Key)",
)
def webhook_exclusions(
    payload: WebhookExclusionIn | WebhookExclusionBatch,
    _key: str = Depends(require_webhook_key),
    db: Session = Depends(get_db),
    odb: Session = Depends(get_optout_db),
) -> ImportOut:
    items = payload.items if isinstance(payload, WebhookExclusionBatch) else [payload]
    rows = [item.model_dump(mode="json") for item in items]
    summary = import_exclusions(
        odb, db, rows, source=OptoutSource.WEBHOOK, actor=Actor.webhook_key(), capture_request=True
    )
    return ImportOut(**summary.__dict__)


# --------------------------------------------------------------------------- #
# Enlace público de baja (para cuando existan los correos publicitarios)
# --------------------------------------------------------------------------- #
def _public_base(request: Request) -> str:
    return settings.public_base_url or str(request.base_url).rstrip("/")


@router.post(
    "/unsubscribe-link",
    response_model=UnsubscribeLinkOut,
    summary="Generar el enlace de baja de un destinatario (para el futuro módulo de envío)",
)
def unsubscribe_link(
    payload: UnsubscribeLinkIn,
    request: Request,
    _admin: AppUser = Depends(require_approved_admin),
) -> UnsubscribeLinkOut:
    token = create_unsubscribe_token(payload.email, payload.campaign_ref)
    url = f"{_public_base(request)}/api/optout/unsubscribe?token={quote(token)}"
    return UnsubscribeLinkOut(
        url=url,
        token=token,
        enabled=settings.optout_public_unsubscribe_enabled,
        list_unsubscribe_header=f"<{url}>",
    )


UNSUB_TEXTS: dict[str, dict[str, str]] = {
    "es": {
        "title": "Dejar de recibir publicidad",
        "intro": "Vas a excluir <strong>{email}</strong> de nuestros correos publicitarios.",
        "reason": "Motivo (opcional)",
        "no_say": "Prefiero no decirlo",
        "NO_INTERESA": "No me interesa",
        "CORREO_INCORRECTO": "No soy el destinatario correcto",
        "SPAM": "Lo considero spam",
        "OTRO": "Otro",
        "submit": "Confirmar la baja",
        "transactional": "Seguirás recibiendo, si aplica, mensajes transaccionales sobre servicios que tengas activos.",
        "done_title": "Listo, no recibirás más publicidad",
        "done": "<strong>{email}</strong> quedó en nuestra lista de exclusión.",
        "close": "Puedes cerrar esta página.",
    },
    "en": {
        "title": "Unsubscribe from marketing emails",
        "intro": "You're about to remove <strong>{email}</strong> from our marketing emails.",
        "reason": "Reason (optional)",
        "no_say": "I'd rather not say",
        "NO_INTERESA": "I'm not interested",
        "CORREO_INCORRECTO": "I'm not the right person",
        "SPAM": "I consider it spam",
        "OTRO": "Other",
        "submit": "Confirm unsubscribe",
        "transactional": "If applicable, you'll still receive transactional messages about services you have active.",
        "done_title": "Done, you won't receive more marketing emails",
        "done": "<strong>{email}</strong> has been added to our exclusion list.",
        "close": "You can close this page.",
    },
}


def _lang(value: str | None) -> str:
    return "en" if (value or "").strip().lower().startswith("en") else "es"


def _page(title: str, body: str, *, status_code: int = 200, language: str = "es") -> HTMLResponse:
    document = f"""<!DOCTYPE html>
<html lang="{_lang(language)}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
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
        headers={
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'"
        },
    )


def _unsubscribe_target(token: str) -> tuple[str, str | None]:
    if not settings.optout_public_unsubscribe_enabled:
        raise api_error(status.HTTP_404_NOT_FOUND, "UNSUBSCRIBE_DISABLED", "Enlace de baja no disponible")
    data = read_unsubscribe_token(token)
    if data is None:
        raise api_error(status.HTTP_400_BAD_REQUEST, "INVALID_LINK", "El enlace de baja no es válido")
    return data


@router.get("/unsubscribe", response_class=HTMLResponse, include_in_schema=False)
def unsubscribe_page(token: str = Query(..., max_length=2048), lang: str | None = Query(None, max_length=8)) -> HTMLResponse:
    email, _campaign = _unsubscribe_target(token)
    language = _lang(lang)
    t = UNSUB_TEXTS[language]
    safe = html.escape(email)
    action = f"?token={quote(token)}" + ("&lang=en" if language == "en" else "")
    options = "".join(
        f'<option value="{code}">{t[code]}</option>' for code in ("NO_INTERESA", "CORREO_INCORRECTO", "SPAM", "OTRO")
    )
    return _page(
        t["title"],
        f"<p>{t['intro'].format(email=safe)}</p>"
        f'<form method="post" action="{html.escape(action)}">'
        f'<label for="r">{t["reason"]}</label><br>'
        f'<select id="r" name="decline_reason"><option value="">{t["no_say"]}</option>{options}</select><br>'
        f'<button type="submit">{t["submit"]}</button></form>'
        f"<p><small>{t['transactional']}</small></p>",
        language=language,
    )


@router.post("/unsubscribe", response_class=HTMLResponse, include_in_schema=False)
def unsubscribe_confirm(
    token: str = Query(..., max_length=2048),
    lang: str | None = Query(None, max_length=8),
    decline_reason: str | None = Form(None),
    db: Session = Depends(get_db),
    odb: Session = Depends(get_optout_db),
) -> HTMLResponse:
    """Confirmación del formulario y también baja en un clic (RFC 8058, List-Unsubscribe-Post)."""
    email, campaign = _unsubscribe_target(token)
    try:
        code = clean_decline_reason(decline_reason)
    except ValueError:
        code = None
    try:
        register_exclusion(
            odb,
            db,
            email=email,
            source=OptoutSource.FUTURE_EMAIL_UNSUBSCRIBE,
            campaign_ref=campaign,
            reason="Baja desde el enlace del correo",
            decline_reason=code,
            actor=Actor.unsubscribe_link(email),
        )
    except ValueError as exc:
        raise api_error(status.HTTP_400_BAD_REQUEST, "INVALID_LINK", "El enlace de baja no es válido") from exc
    try:
        from app.mail.engine import on_unsubscribe

        on_unsubscribe(email)  # detiene su ruta de envío al instante
    except Exception:  # noqa: BLE001 - la baja ya quedó registrada; el motor lo revisa antes de enviar
        log.exception("No se pudo detener la ruta de envío de %s", email)
    language = _lang(lang)
    t = UNSUB_TEXTS[language]
    return _page(
        t["done_title"],
        f"<p>{t['done'].format(email=html.escape(email))}</p><p><small>{t['close']}</small></p>",
        language=language,
    )
