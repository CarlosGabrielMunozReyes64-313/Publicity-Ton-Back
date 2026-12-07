"""Lista de supresión con el contrato del antiguo CRM (/api/crm/suppressions y /api/suppressions).

Los datos son los mismos de /api/optout (tabla optout.excluded_contacts): una baja registrada por
cualquiera de las dos rutas se ve en ambas, bloquea la ingesta y marca los contactos.

POST /decline — tres modos, idempotente (201 created · 200 already_suppressed):
1. Manual: `Authorization: Bearer <token>` de un ADMIN u OPERATOR.
   {email, nit?, phone?, contact_id?, decline_reason?, decline_source?: MANUAL_ADMIN|EXTERNAL_IMPORT,
    campaign_reference?, reason?, notes?}
2. Webhook firmado (SUPPRESSION_WEBHOOK_SECRET): cabecera `X-Signature: t=<unix>,v1=<hmac>`.
3. Enlace público firmado (OPTOUT_PUBLIC_UNSUBSCRIBE_ENABLED=true): `?token=…` (o "token" en el
   cuerpo). Admite la baja en un clic de RFC 8058 y el formulario HTML de GET /decline.
"""

from __future__ import annotations

import html
import json
import math
import re
from typing import Any
from urllib.parse import parse_qs, quote

from fastapi import APIRouter, Depends, Query, Request, status
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import ValidationError
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.config import settings
from app.constants import OptoutSource, UserRole
from app.core.errors import api_error
from app.core.logbus import get_logger
from app.core.nit import NitError, normalize_nit
from app.core.optout import import_exclusions, register_exclusion
from app.core.ratelimit import SlidingWindowLimiter
from app.core.tokens import create_unsubscribe_token, looks_like_jwt, read_unsubscribe_token
from app.crm.audit import Actor
from app.crm.compat import CRM_SOURCES, crm_eligibility, crm_suppression, optout_source
from app.crm.context import current_request
from app.crm.marketing import get_marketing_eligibility
from app.crm.schemas import CrmImportIn, CrmImportRecord, ManualDeclineIn, PublicDeclineIn, WebhookDeclineIn
from app.crm.signatures import verify_webhook_signature
from app.database import SessionLocal, get_db, get_optout_db, optout_session
from app.models import AppUser
from app.models_optout import ExcludedContact
from app.security import Principal, client_ip, require_approved_admin, require_user_or_webhook_key, require_viewer, resolve_user

log = get_logger("crm")

PUBLIC_MESSAGE = "Tu correo fue retirado de nuestras comunicaciones publicitarias. No volverás a recibirlas."
MAX_DECLINE_BODY = 64 * 1024

# Modos públicos (enlace y webhook): 60 por minuto por IP. El modo con sesión no se limita.
_public_limiter = SlidingWindowLimiter(60, 60)


def reset_public_limiter() -> None:
    _public_limiter.reset()


def _strict_nit(raw: str | None) -> str | None:
    """NIT como lo validaba el CRM (colombiano, DV de la DIAN). Devuelve la base."""
    if not raw:
        return None
    try:
        base, _dv = normalize_nit(raw, "CO")
    except NitError as exc:
        raise api_error(422, "INVALID_NIT", str(exc)) from exc
    return base


def _public_page(title: str, body: str, status_code: int = 200) -> HTMLResponse:
    document = f"""<!doctype html><html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">
<title>{html.escape(title)}</title><style>body{{font-family:system-ui,sans-serif;max-width:32rem;margin:4rem auto;
padding:0 1.25rem;color:#1f2937;line-height:1.55}}button{{font:inherit;padding:.6rem 1.1rem;border-radius:.5rem;
border:0;background:#111827;color:#fff;cursor:pointer}}button:focus-visible{{outline:3px solid #93c5fd;outline-offset:2px}}
select{{font:inherit;padding:.4rem;margin:.5rem 0 1rem}}</style></head>
<body><h1 style="font-size:1.4rem">{html.escape(title)}</h1>{body}</body></html>"""
    return HTMLResponse(
        document,
        status_code=status_code,
        headers={
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'"
        },
    )


def _wants_html(request: Request) -> bool:
    accept = request.headers.get("accept", "")
    content_type = request.headers.get("content-type", "")
    if "application/x-www-form-urlencoded" in content_type and "application/json" not in accept:
        return True
    return "text/html" in accept and "application/json" not in accept


def _mask(email: str) -> str:
    return re.sub(r"^(.)(.*)(@.*)$", lambda m: m.group(1) + "•" * min(len(m.group(2)), 6) + m.group(3), email)


def _parse_body(raw: bytes, content_type: str) -> dict[str, Any]:
    if not raw:
        return {}
    if "application/x-www-form-urlencoded" in content_type:
        parsed = parse_qs(raw.decode("utf-8", errors="replace"), keep_blank_values=True)
        return {key: values[-1] for key, values in parsed.items()}
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise api_error(status.HTTP_400_BAD_REQUEST, "INVALID_JSON", "El cuerpo no es un JSON válido") from exc
    if not isinstance(data, dict):
        raise api_error(422, "VALIDATION_ERROR", "El cuerpo debe ser un objeto JSON")
    return data


def _validate(model, data: dict[str, Any]):  # type: ignore[no-untyped-def]
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        details = [
            {"path": ".".join(str(part) for part in err.get("loc", ())), "message": err.get("msg", "")}
            for err in exc.errors()
        ]
        raise api_error(422, "VALIDATION_ERROR", "Datos inválidos: " + "; ".join(
            f"{d['path']}: {d['message']}" for d in details
        )) from exc


def _record(**kwargs: Any):  # type: ignore[no-untyped-def]
    """register_exclusion con sesiones propias (se ejecuta en un hilo)."""
    with optout_session() as odb, SessionLocal() as db:
        try:
            return register_exclusion(odb, db, **kwargs)
        except NitError as exc:
            raise api_error(422, "INVALID_NIT", str(exc)) from exc
        except ValueError as exc:
            raise api_error(422, "INVALID_EMAIL" if "orreo" in str(exc) else "VALIDATION_ERROR", str(exc)) from exc


def build_router(prefix: str, *, legacy: bool = False) -> APIRouter:
    router = APIRouter(prefix=prefix, tags=["CRM · supresiones (opt-out)"], include_in_schema=not legacy)
    decline_path = f"{prefix}/decline"

    @router.post("/decline", summary="Registrar una baja: sesión ADMIN/OPERATOR, enlace firmado o webhook HMAC")
    async def decline(request: Request) -> Any:
        raw = await request.body()
        if len(raw) > MAX_DECLINE_BODY:
            raise api_error(413, "PAYLOAD_TOO_LARGE", "El cuerpo de la petición es demasiado grande")
        content_type = request.headers.get("content-type", "")
        authorization = request.headers.get("authorization", "")
        bearer = authorization[7:].strip() if authorization.lower().startswith("bearer ") else ""
        signature = request.headers.get("x-signature")
        meta = current_request()
        ip = meta.ip if meta else client_ip(request)
        user_agent = meta.user_agent if meta else request.headers.get("user-agent")

        if not bearer:
            wait = _public_limiter.retry_after(f"decline|{ip}")
            if wait:
                raise api_error(429, "TOO_MANY_REQUESTS", "Demasiadas solicitudes. Inténtalo más tarde.",
                                headers={"Retry-After": str(wait)})
            _public_limiter.hit(f"decline|{ip}")

        # 1) Manual con sesión
        if bearer:
            if not looks_like_jwt(bearer):
                raise api_error(401, "INVALID_TOKEN", "Token inválido")
            user = await run_in_threadpool(_resolve, bearer)
            if user.role not in (UserRole.ADMIN, UserRole.OPERATOR):
                raise api_error(403, "FORBIDDEN", "Se requiere el rol ADMIN u OPERATOR")
            body = _validate(ManualDeclineIn, _parse_body(raw, content_type))
            nit = _strict_nit(body.nit)
            result = await run_in_threadpool(
                _record,
                email=body.email,
                nit=nit,
                phone=body.phone,
                contact_id=body.contact_id,
                decline_reason=body.decline_reason,
                reason=body.reason,
                notes=body.notes,
                source=optout_source(body.decline_source),
                campaign_ref=body.campaign_reference,
                registered_by=user.id,
                ip_address=ip,
                user_agent=user_agent,
                actor=Actor.user(user),
            )
            return JSONResponse(
                jsonable(
                    {
                        "status": "created" if result.created else "already_suppressed",
                        "suppression": crm_suppression(result.exclusion),
                        "contactsAffected": result.contacts_affected,
                        "scrapedContactsFlagged": result.scraped_contacts_flagged,
                    }
                ),
                status_code=201 if result.created else 200,
            )

        # 2) Webhook firmado (HMAC)
        if signature:
            secret = settings.suppression_webhook_secret
            if not secret:
                raise api_error(404, "NOT_FOUND", "Webhook de bajas no habilitado (SUPPRESSION_WEBHOOK_SECRET)")
            if not verify_webhook_signature(
                raw, signature, secret, tolerance_seconds=settings.suppression_webhook_tolerance_seconds
            ):
                log.warning("Webhook de bajas rechazado: firma X-Signature inválida o expirada (cliente %s)", ip)
                raise api_error(401, "INVALID_SIGNATURE", "Firma X-Signature inválida o expirada")
            body = _validate(WebhookDeclineIn, _parse_body(raw, content_type))
            nit = _strict_nit(body.nit)
            result = await run_in_threadpool(
                _record,
                email=body.email,
                nit=nit,
                phone=body.phone,
                decline_reason=body.decline_reason,
                source=OptoutSource.WEBHOOK,
                campaign_ref=body.campaign_reference,
                ip_address=ip,
                user_agent=user_agent,
                actor=Actor.signed_webhook(),
            )
            return JSONResponse(
                {"status": "created" if result.created else "already_suppressed", "id": str(result.exclusion.id)},
                status_code=201 if result.created else 200,
            )

        # 3) Enlace público con token firmado
        data = _parse_body(raw, content_type)
        token = request.query_params.get("token") or (data.get("token") if isinstance(data.get("token"), str) else None)
        if token:
            if not settings.optout_public_unsubscribe_enabled:
                raise api_error(404, "NOT_FOUND", "Enlace de baja no habilitado")
            payload = read_unsubscribe_token(token)
            if payload is None:
                if _wants_html(request):
                    return _public_page("Enlace no válido", "<p>El enlace es inválido o expiró.</p>", 400)
                raise api_error(400, "INVALID_TOKEN", "El enlace de baja es inválido o expiró")
            email, campaign = payload
            body = _validate(PublicDeclineIn, data)
            await run_in_threadpool(
                _record,
                email=email,
                decline_reason=body.decline_reason,
                source=OptoutSource.FUTURE_EMAIL_UNSUBSCRIBE,
                campaign_ref=campaign,
                reason="Baja desde el enlace del correo",
                ip_address=ip,
                user_agent=user_agent,
                actor=Actor.unsubscribe_link(email),
            )
            # Misma respuesta siempre: no revela si el correo existía en la base
            if _wants_html(request):
                return _public_page("Suscripción cancelada", f"<p>{PUBLIC_MESSAGE}</p>")
            return {"status": "unsubscribed", "message": PUBLIC_MESSAGE}

        raise api_error(
            401, "UNAUTHENTICATED", "Usa un token de sesión, un enlace de baja firmado o un webhook firmado"
        )

    @router.get("/decline", response_class=HTMLResponse, summary="Página de confirmación del enlace de baja")
    def decline_page(request: Request, token: str = Query("", max_length=4096)) -> HTMLResponse:
        if not settings.optout_public_unsubscribe_enabled:
            raise api_error(404, "NOT_FOUND", "Enlace de baja no habilitado")
        ip = client_ip(request)
        wait = _public_limiter.retry_after(f"decline|{ip}")
        if wait:
            raise api_error(429, "TOO_MANY_REQUESTS", "Demasiadas solicitudes. Inténtalo más tarde.",
                            headers={"Retry-After": str(wait)})
        _public_limiter.hit(f"decline|{ip}")
        payload = read_unsubscribe_token(token) if token else None
        if payload is None:
            return _public_page("Enlace no válido", "<p>El enlace es inválido o expiró.</p>", 400)
        email, _campaign = payload
        action = html.escape(f"{decline_path}?token={quote(token)}")
        return _public_page(
            "Cancelar suscripción",
            f"""<p>Vas a dejar de recibir correos publicitarios en <strong>{html.escape(_mask(email))}</strong>.</p>
<form method="post" action="{action}"><label for="r">Motivo (opcional)</label><br>
<select id="r" name="decline_reason"><option value="">Prefiero no decirlo</option>
<option value="NO_INTERESA">No me interesa</option><option value="CORREO_INCORRECTO">No soy el destinatario correcto</option>
<option value="SPAM">Lo considero spam</option><option value="OTRO">Otro</option></select><br>
<button type="submit">Confirmar baja</button></form>""",
        )

    @router.post("/import", status_code=status.HTTP_201_CREATED, summary="Importación histórica (solo ADMIN, máx. 5000)")
    def import_records(
        payload: CrmImportIn,
        admin: AppUser = Depends(require_approved_admin),
        db: Session = Depends(get_db),
        odb: Session = Depends(get_optout_db),
    ) -> JSONResponse:
        invalid: list[dict[str, Any]] = []
        rows: list[dict[str, Any]] = []
        for index, raw in enumerate(payload.records):
            if not isinstance(raw, dict):
                invalid.append({"index": index, "error": "El registro debe ser un objeto"})
                continue
            try:
                record = CrmImportRecord.model_validate(raw)
            except ValidationError as exc:
                invalid.append({
                    "index": index,
                    "error": "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()),
                })
                continue
            try:
                nit = normalize_nit(record.nit, "CO")[0] if record.nit else None
            except NitError as exc:
                invalid.append({"index": index, "error": str(exc)})
                continue
            rows.append({
                "_index": index,
                "email": record.email,
                "nit": nit,
                "phone": record.phone,
                "decline_reason": record.decline_reason,
                "campaign_ref": record.campaign_reference,
                "declined_at": record.declined_at,
            })
        summary = import_exclusions(
            odb, db, rows, source=OptoutSource.IMPORT, registered_by=admin.id, actor=Actor.user(admin)
        ) if rows else None
        if summary is not None:
            for problem in summary.invalid:
                original = rows[problem["row"] - 1]["_index"]
                invalid.append({"index": original, "error": problem["error"]})
        invalid.sort(key=lambda item: item["index"])
        inserted = summary.inserted if summary else 0
        already = summary.already_excluded if summary else 0
        return JSONResponse(
            {
                "received": len(payload.records),
                "inserted": inserted,
                "already_suppressed": already,
                "invalid": invalid,
                "contacts_affected": summary.contacts_affected if summary else 0,
                "scraped_contacts_flagged": summary.scraped_contacts_flagged if summary else 0,
            },
            status_code=status.HTTP_201_CREATED,
        )

    @router.get("", summary="Listado paginado (cualquier usuario aprobado)")
    def list_suppressions(
        q: str | None = Query(None, max_length=254),
        source: str | None = Query(None, description=" · ".join(CRM_SOURCES)),
        page: int = Query(1, ge=1),
        page_size: int = Query(50, ge=1, le=200),
        _user: AppUser = Depends(require_viewer),
        odb: Session = Depends(get_optout_db),
    ) -> dict:
        stmt = select(ExcludedContact)
        if q and q.strip():
            term = q.strip().lower()
            nit_term = re.sub(r"[\s.,]", "", term).split("-")[0].upper()
            stmt = stmt.where(or_(ExcludedContact.email.like(f"%{term}%"), ExcludedContact.nit.like(f"%{nit_term}%")))
        if source:
            try:
                stmt = stmt.where(ExcludedContact.source == optout_source(source))
            except ValueError as exc:
                raise api_error(422, "VALIDATION_ERROR", f"source inválido: usa {', '.join(CRM_SOURCES)}") from exc
        total = odb.scalar(select(func.count()).select_from(stmt.subquery())) or 0
        items = odb.scalars(
            stmt.order_by(ExcludedContact.declined_at.desc(), ExcludedContact.id)
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
        return {
            "items": [crm_suppression(item) for item in items],
            "total": total,
            "page": page,
            "page_size": page_size,
            "pages": max(1, math.ceil(total / page_size)),
        }

    @router.get("/check", summary="canSendMarketingEmail con el motivo (usuario o X-API-Key)")
    def check(
        email: str = Query(..., max_length=254),
        _principal: Principal = Depends(require_user_or_webhook_key),
        db: Session = Depends(get_db),
        odb: Session = Depends(get_optout_db),
    ) -> dict:
        return crm_eligibility(get_marketing_eligibility(email, db, odb))

    @router.get("/unsubscribe-url", summary="Enlace firmado de baja para un destinatario (solo ADMIN)")
    def unsubscribe_url(
        request: Request,
        email: str = Query(..., max_length=254),
        campaign: str | None = Query(None, max_length=150),
        _admin: AppUser = Depends(require_approved_admin),
    ) -> dict:
        base = settings.public_base_url or str(request.base_url).rstrip("/")
        token = create_unsubscribe_token(email, campaign)
        url = f"{base}{decline_path}?token={quote(token)}"
        return {
            "url": url,
            "token": token,
            "enabled": settings.optout_public_unsubscribe_enabled,
            "expiresInDays": settings.unsubscribe_token_ttl_days or None,
            "headers": {"List-Unsubscribe": f"<{url}>", "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"},
        }

    return router


def _resolve(token: str) -> AppUser:
    with SessionLocal() as db:
        user = resolve_user(db, token)
        db.expunge(user)
        return user


def jsonable(data: Any) -> Any:
    from fastapi.encoders import jsonable_encoder

    return jsonable_encoder(data)

