from __future__ import annotations

import logging
import time
from collections import defaultdict

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.core.logbus import get_logger
from app.core.providers import (
    ExtractionTask,
    ProviderError,
    ServiceExhaustedError,
    ServiceSnapshot,
    build_ai_client,
    gemini_url,
    run_provider,
)
from app.core.quota import refresh_daily_limits, reset_service_quota, today_key
from app.core.tokens import looks_like_jwt
from app.crm import audit
from app.crm.audit import Actor
from app.database import SessionLocal, get_db
from app.models import AgentService, utcnow
from app.schemas.service import (
    BulkResetResult,
    ServiceCreate,
    ServiceExport,
    ServiceExportItem,
    ServiceImportIn,
    ServiceImportItem,
    ServiceImportResult,
    ServiceOut,
    ServiceTestConfig,
    ServiceTestResult,
    ServiceToggle,
    ServiceUpdate,
)
from app.security import mask_secret, require_admin, require_panel_reader, resolve_user

# Lectura (lista y detalle de los agentes): cualquier usuario aprobado, también viewer.
# Lo que cambia algo, prueba servicios o exporta claves exige admin u operator (_EDIT).
router = APIRouter(prefix="/api/services", tags=["services"], dependencies=[Depends(require_panel_reader)])
_EDIT = [Depends(require_admin)]
log = get_logger("services")

_WEBHOOK_TYPES = {"n8n", "make", "zapier", "botpress"}


def _snapshot(svc: AgentService) -> ServiceSnapshot:
    return ServiceSnapshot(
        id=svc.id, name=svc.name, service_type=svc.service_type, endpoint_url=svc.endpoint_url,
        api_key=svc.api_key, model_name=svc.model_name, batch_size=svc.batch_size, priority=svc.priority,
    )


def _effective_endpoint(svc: AgentService) -> str | None:
    if svc.service_type == "gemini":
        return gemini_url(_snapshot(svc))
    if svc.service_type == "dify":
        base = (svc.endpoint_url or settings.dify_default_url).rstrip("/")
        if base.endswith(("/workflows/run", "/completion-messages", "/chat-messages")):
            return base
        return base + "/chat-messages"
    if svc.service_type == "coze":
        return svc.endpoint_url or settings.coze_default_url
    if svc.service_type == "openai_compatible" and svc.endpoint_url:
        base = svc.endpoint_url.rstrip("/")
        return base if base.endswith("/chat/completions") else base + "/chat/completions"
    return svc.endpoint_url


def _effective_endpoint_for(snapshot: ServiceSnapshot) -> str | None:
    probe = AgentService(
        service_type=snapshot.service_type, endpoint_url=snapshot.endpoint_url, model_name=snapshot.model_name
    )
    return _effective_endpoint(probe)


def to_out(svc: AgentService) -> ServiceOut:
    if not svc.is_active:
        state = "inactive"
    elif svc.daily_limit_reached:
        state = "exhausted"
    else:
        state = "active"
    return ServiceOut(
        id=svc.id,
        name=svc.name,
        service_type=svc.service_type,  # type: ignore[arg-type]
        endpoint_url=svc.endpoint_url,
        effective_endpoint=_effective_endpoint(svc),
        model_name=svc.model_name,
        batch_size=svc.batch_size,
        is_active=svc.is_active,
        daily_limit_reached=svc.daily_limit_reached,
        requests_count=svc.requests_count,
        total_requests=svc.total_requests,
        priority=svc.priority,
        consecutive_failures=svc.consecutive_failures,
        last_error=svc.last_error,
        last_used_at=svc.last_used_at,
        limit_reached_at=svc.limit_reached_at,
        created_at=svc.created_at,
        updated_at=svc.updated_at,
        has_api_key=bool(svc.api_key),
        api_key_masked=mask_secret(svc.api_key),
        status=state,  # type: ignore[arg-type]
    )


def _validate(service_type: str, endpoint_url: str | None, api_key: str | None, model_name: str | None) -> None:
    errors: list[str] = []
    if endpoint_url and not endpoint_url.lower().startswith(("http://", "https://")):
        errors.append("endpoint_url debe comenzar por http:// o https://")
    if service_type == "gemini" and not api_key:
        errors.append("Gemini requiere api_key (Google AI Studio)")
    if service_type == "openai_compatible":
        if not endpoint_url:
            errors.append("openai_compatible requiere endpoint_url (ej. https://api.openai.com/v1)")
        if not model_name:
            errors.append("openai_compatible requiere model_name")
    if service_type == "dify" and not api_key:
        errors.append("Dify requiere la API key de la app")
    if service_type == "coze":
        if not api_key:
            errors.append("Coze requiere un token de acceso personal (PAT)")
        if not model_name:
            errors.append("Coze requiere workflow_id (o bot_id si usas /v3/chat) en model_name")
    if service_type in _WEBHOOK_TYPES and not endpoint_url:
        errors.append(f"{service_type} requiere endpoint_url (URL del webhook del flujo)")
    if errors:
        raise HTTPException(status_code=422, detail=errors)


def _apply_defaults(svc: AgentService) -> None:
    if svc.service_type == "gemini" and not svc.model_name:
        svc.model_name = settings.gemini_default_model


def _get_or_404(db: Session, service_id: int) -> AgentService:
    svc = db.get(AgentService, service_id)
    if svc is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Servicio no encontrado")
    return svc


@router.get("", response_model=list[ServiceOut], summary="Lista servicios en orden de turno")
def list_services(db: Session = Depends(get_db)) -> list[ServiceOut]:
    refresh_daily_limits(db)
    rows = db.execute(select(AgentService).order_by(AgentService.priority, AgentService.id)).scalars().all()
    return [to_out(r) for r in rows]


@router.post("", dependencies=_EDIT, response_model=ServiceOut, status_code=status.HTTP_201_CREATED, summary="Crea un servicio")
def create_service(body: ServiceCreate, db: Session = Depends(get_db)) -> ServiceOut:
    _validate(body.service_type, body.endpoint_url, body.api_key, body.model_name)
    svc = AgentService(
        name=body.name,
        service_type=body.service_type,
        endpoint_url=body.endpoint_url,
        api_key=body.api_key,
        model_name=body.model_name,
        batch_size=body.batch_size,
        is_active=body.is_active,
        priority=body.priority,
        quota_date=today_key(),
    )
    _apply_defaults(svc)
    db.add(svc)
    db.commit()
    db.refresh(svc)
    log.info("Servicio creado: %s [%s], lote de %d, turno %d", svc.name, svc.service_type, svc.batch_size, svc.priority)
    return to_out(svc)


@router.post("/reset-all", dependencies=_EDIT, response_model=BulkResetResult, summary="Reinicia la cuota diaria de todos")
def reset_all(db: Session = Depends(get_db)) -> BulkResetResult:
    rows = db.execute(select(AgentService)).scalars().all()
    for svc in rows:
        reset_service_quota(svc)
    db.commit()
    log.info("Cuota diaria reiniciada en %d servicios", len(rows))
    return BulkResetResult(reset=len(rows))


# --------------------------------------------------------------------------- #
# Exportar / importar la configuración de los agentes (copia de seguridad o traspaso)
# --------------------------------------------------------------------------- #
_CONFIG_FIELDS = ("name", "endpoint_url", "model_name", "batch_size", "is_active", "priority")


def _request_actor(request: Request) -> Actor:
    """Quién hizo la operación: un usuario con sesión o la clave de administración."""
    auth = request.headers.get("authorization") or ""
    token = request.headers.get("x-admin-key") or (auth[7:].strip() if auth.lower().startswith("bearer ") else "")
    if token and looks_like_jwt(token):
        try:
            with SessionLocal() as db:
                return Actor.user(resolve_user(db, token))
        except HTTPException:
            pass
    return Actor.admin_key()


def _wanted_config(item: ServiceExportItem) -> dict[str, object]:
    """Valores del archivo normalizados como se guardan (modelo por defecto de Gemini incluido)."""
    model_name = item.model_name or None
    if item.service_type == "gemini" and not model_name:
        model_name = settings.gemini_default_model
    return {
        "name": item.name.strip(),
        "endpoint_url": item.endpoint_url or None,
        "model_name": model_name,
        "batch_size": item.batch_size,
        "is_active": item.is_active,
        "priority": item.priority,
    }


def _validation_errors(service_type: str, endpoint_url, api_key, model_name) -> list[str]:  # type: ignore[no-untyped-def]
    try:
        _validate(service_type, endpoint_url, api_key, model_name)
    except HTTPException as exc:
        detail = exc.detail
        return [str(d) for d in detail] if isinstance(detail, list) else [str(detail)]
    return []


@router.get(
    "/export",
    dependencies=_EDIT,
    response_model=ServiceExport,
    summary="Exporta la configuración de todos los agentes (para copia de seguridad o para otro backend)",
)
def export_services(
    request: Request,
    include_keys: bool = Query(default=True, description="Incluye las claves completas de cada agente"),
    db: Session = Depends(get_db),
) -> ServiceExport:
    rows = db.execute(select(AgentService).order_by(AgentService.priority, AgentService.id)).scalars().all()
    items = [
        ServiceExportItem(
            name=svc.name,
            service_type=svc.service_type,  # type: ignore[arg-type]
            endpoint_url=svc.endpoint_url,
            api_key=svc.api_key if include_keys else None,
            model_name=svc.model_name,
            batch_size=svc.batch_size,
            is_active=svc.is_active,
            priority=svc.priority,
        )
        for svc in rows
    ]
    summary = f"{len(items)} agentes · claves {'incluidas' if include_keys else 'omitidas'}"
    audit.record_now(
        "services.export",
        actor=_request_actor(request),
        entity_type="agent_services",
        summary=summary,
        details={"count": len(items), "include_keys": include_keys},
    )
    log.info("Configuración de agentes exportada: %s", summary)
    return ServiceExport(exported_at=utcnow(), includes_api_keys=include_keys, services=items)


@router.post(
    "/import",
    dependencies=_EDIT,
    response_model=ServiceImportResult,
    summary="Importa la configuración de agentes de un archivo exportado (sin duplicar los existentes)",
)
def import_services(body: ServiceImportIn, request: Request, db: Session = Depends(get_db)) -> ServiceImportResult:
    existing = db.execute(select(AgentService).order_by(AgentService.priority, AgentService.id)).scalars().all()
    by_name: dict[tuple[str, str], list[AgentService]] = defaultdict(list)
    by_key: dict[tuple[str, str], list[AgentService]] = defaultdict(list)
    for svc in existing:
        by_name[(svc.service_type, svc.name.strip().casefold())].append(svc)
        if svc.api_key:
            by_key[(svc.service_type, svc.api_key)].append(svc)
    matched: set[int] = set()

    def take(candidates: list[AgentService]) -> AgentService | None:
        for svc in candidates:
            if svc.id not in matched:
                matched.add(svc.id)
                return svc
        return None

    errors: list[str] = []
    items: list[ServiceImportItem] = []
    created_rows: list[tuple[int, AgentService]] = []

    for index, item in enumerate(body.services, start=1):
        wanted = _wanted_config(item)
        target = take(by_name[(item.service_type, str(wanted["name"]).casefold())])
        if target is None and item.api_key:
            target = take(by_key[(item.service_type, item.api_key)])

        if target is not None:
            changes = [field for field in _CONFIG_FIELDS if getattr(target, field) != wanted[field]]
            for field in changes:
                setattr(target, field, wanted[field])
            if item.api_key and item.api_key != target.api_key:
                target.api_key = item.api_key
                changes.append("api_key")
            problems = _validation_errors(target.service_type, target.endpoint_url, target.api_key, target.model_name)
            items.append(
                ServiceImportItem(
                    name=target.name,
                    service_type=target.service_type,  # type: ignore[arg-type]
                    action="updated" if changes else "unchanged",
                    id=target.id,
                    changes=changes,
                )
            )
        else:
            problems = _validation_errors(item.service_type, wanted["endpoint_url"], item.api_key, wanted["model_name"])
            svc = AgentService(service_type=item.service_type, api_key=item.api_key, quota_date=today_key(), **wanted)
            db.add(svc)
            created_rows.append((len(items), svc))
            items.append(
                ServiceImportItem(name=svc.name, service_type=item.service_type, action="created")  # type: ignore[arg-type]
            )
        errors.extend(f"#{index} {wanted['name']}: {problem}" for problem in problems)

    if body.mode == "replace":
        for svc in existing:
            if svc.id not in matched:
                items.append(
                    ServiceImportItem(
                        name=svc.name, service_type=svc.service_type, action="deleted", id=svc.id  # type: ignore[arg-type]
                    )
                )
                db.delete(svc)

    if errors:
        db.rollback()
        log.warning("Importación de agentes rechazada: %s", "; ".join(errors)[:300])
        raise HTTPException(422, detail=errors)

    counts = {action: sum(1 for i in items if i.action == action) for action in ("created", "updated", "unchanged", "deleted")}
    if body.dry_run:
        db.rollback()
    else:
        db.commit()
        for position, svc in created_rows:
            items[position].id = svc.id
        summary = (
            f"{counts['created']} creados · {counts['updated']} actualizados · "
            f"{counts['unchanged']} sin cambios · {counts['deleted']} eliminados ({body.mode})"
        )
        audit.record_now(
            "services.import",
            actor=_request_actor(request),
            entity_type="agent_services",
            summary=summary,
            details={"mode": body.mode, **counts, "names": [i.name for i in items if i.action != "unchanged"][:50]},
        )
        log.info("Configuración de agentes importada: %s", summary)

    return ServiceImportResult(mode=body.mode, dry_run=body.dry_run, items=items, **counts)


@router.get("/{service_id}", response_model=ServiceOut)
def get_service(service_id: int, db: Session = Depends(get_db)) -> ServiceOut:
    return to_out(_get_or_404(db, service_id))


@router.put("/{service_id}", dependencies=_EDIT, response_model=ServiceOut, summary="Edita un servicio (parcial)")
@router.patch("/{service_id}", dependencies=_EDIT, response_model=ServiceOut, include_in_schema=False)
def update_service(service_id: int, body: ServiceUpdate, db: Session = Depends(get_db)) -> ServiceOut:
    svc = _get_or_404(db, service_id)
    data = body.model_dump(exclude_unset=True)
    if "api_key" in data:
        key = data.pop("api_key")
        if key is not None:
            svc.api_key = key.strip() or None
    for field in ("endpoint_url", "model_name"):
        if field in data:
            value = data.pop(field)
            setattr(svc, field, (value or "").strip() or None)
    if "name" in data and data["name"] is not None:
        data["name"] = data["name"].strip()
    for field, value in data.items():
        if value is not None:
            setattr(svc, field, value)
    _validate(svc.service_type, svc.endpoint_url, svc.api_key, svc.model_name)
    _apply_defaults(svc)
    db.commit()
    db.refresh(svc)
    log.info("Servicio actualizado: %s [%s]", svc.name, svc.service_type)
    return to_out(svc)


@router.patch("/{service_id}/toggle", dependencies=_EDIT, response_model=ServiceOut, summary="Activa o desactiva un servicio")
def toggle_service(service_id: int, body: ServiceToggle | None = None, db: Session = Depends(get_db)) -> ServiceOut:
    svc = _get_or_404(db, service_id)
    svc.is_active = (not svc.is_active) if body is None or body.is_active is None else body.is_active
    db.commit()
    log.info("Servicio %s: %s", "activado" if svc.is_active else "desactivado", svc.name)
    db.refresh(svc)
    return to_out(svc)


@router.post("/{service_id}/reset-limit", dependencies=_EDIT, response_model=ServiceOut, summary="Reinicia la cuota diaria")
def reset_limit(service_id: int, db: Session = Depends(get_db)) -> ServiceOut:
    svc = _get_or_404(db, service_id)
    reset_service_quota(svc)
    db.commit()
    log.info("Cuota diaria reiniciada: %s vuelve a la rotación", svc.name)
    db.refresh(svc)
    return to_out(svc)


_SAMPLE_TASK = dict(
    url="https://publicity-ton.local/prueba",
    title="Página de prueba Publicity-Ton",
    content=(
        "Empresa Demo S.A.S. · Contáctanos: ventas@empresa-demo.com · Tel. +57 300 123 4567 · "
        "Soporte técnico: soporte@empresa-demo.com · Publicado el 2024-05-12 · Precio $1.250.000"
    ),
    candidate_emails=["ventas@empresa-demo.com", "soporte@empresa-demo.com"],
    candidate_phones=["+573001234567"],
    job_id="test",
    batch_id="test",
    task_id="test",
    is_test=True,
)


async def _run_test(snapshot: ServiceSnapshot, service_id: int | None) -> ServiceTestResult:
    """Ejecuta el proveedor con una página de ejemplo y resume el resultado."""
    task = ExtractionTask(**_SAMPLE_TASK)
    started = time.perf_counter()
    async with build_ai_client() as client:
        try:
            result = await run_provider(client, snapshot, task)
            return ServiceTestResult(
                ok=True,
                service_id=service_id,
                service_type=snapshot.service_type,  # type: ignore[arg-type]
                status="delegated" if result.delegated else "ok",
                message=(
                    "Webhook aceptado: el flujo devolverá los contactos de forma asíncrona"
                    if result.delegated
                    else f"Conexión correcta: {len(result.contacts)} contactos devueltos"
                ),
                latency_ms=result.latency_ms,
                contacts=result.contacts[:20],
                raw_preview=result.raw_preview,
            )
        except ProviderError as exc:
            return ServiceTestResult(
                ok=False,
                service_id=service_id,
                service_type=snapshot.service_type,  # type: ignore[arg-type]
                status="exhausted" if isinstance(exc, ServiceExhaustedError) else "error",
                message=str(exc)[:500],
                latency_ms=int((time.perf_counter() - started) * 1000),
                contacts=[],
            )


@router.post(
    "/test-config",
    dependencies=_EDIT,
    response_model=ServiceTestResult,
    summary="Prueba una URL/clave de servicio sin guardarla (Gemini, n8n, Dify, Make, Zapier, Coze, Botpress, OpenAI-compatible)",
)
async def test_service_config(body: ServiceTestConfig, db: Session = Depends(get_db)) -> ServiceTestResult:
    api_key = body.api_key
    if not api_key and body.service_id is not None:
        stored = db.get(AgentService, body.service_id)
        api_key = stored.api_key if stored else None
    model_name = body.model_name or (settings.gemini_default_model if body.service_type == "gemini" else None)
    _validate(body.service_type, body.endpoint_url, api_key, model_name)
    snapshot = ServiceSnapshot(
        id=0,
        name=body.name,
        service_type=body.service_type,
        endpoint_url=body.endpoint_url,
        api_key=api_key,
        model_name=model_name,
        batch_size=body.batch_size,
        priority=body.priority,
    )
    outcome = await _run_test(snapshot, body.service_id)
    log.log(
        logging.INFO if outcome.ok else logging.WARNING,
        "Prueba sin guardar de %s [%s] → %s: %s (%d ms) %s",
        body.name, body.service_type, _effective_endpoint_for(snapshot) or "-", outcome.status,
        outcome.latency_ms, outcome.message[:200],
    )
    return outcome


@router.post("/{service_id}/test", dependencies=_EDIT, response_model=ServiceTestResult, summary="Prueba la conexión del servicio")
async def test_service(service_id: int, db: Session = Depends(get_db)) -> ServiceTestResult:
    svc = _get_or_404(db, service_id)
    outcome = await _run_test(_snapshot(svc), svc.id)
    svc.requests_count += 1
    svc.total_requests += 1
    svc.last_used_at = utcnow()
    if not outcome.ok:
        svc.last_error = outcome.message
    db.commit()
    log.log(
        logging.INFO if outcome.ok else logging.WARNING,
        "Prueba de %s [%s]: %s (%s) %s",
        svc.name, svc.service_type, outcome.status, f"{outcome.latency_ms} ms", outcome.message[:200],
    )
    return outcome


@router.delete("/{service_id}", dependencies=_EDIT, status_code=status.HTTP_204_NO_CONTENT, summary="Elimina un servicio")
def delete_service(service_id: int, db: Session = Depends(get_db)) -> Response:
    svc = _get_or_404(db, service_id)
    name = svc.name
    db.delete(svc)
    db.commit()
    log.info("Servicio eliminado: %s", name)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
