from __future__ import annotations

import logging
import re
import secrets
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status

from app.config import get_webhook_api_keys, rotate_webhook_key, settings, webhook_key_from_env
from app.constants import ORIGIN_ALIASES, WEBHOOK_ORIGINS
from app.core.logbus import get_logger
from app.core.normalizer import normalize_contact_dicts
from app.core.storage import save_contacts
from app.crm import audit
from app.crm.audit import Actor
from app.crm.guard import SuppressionUnavailable
from app.schemas.webhook import IngestPayload, IngestResponse, RotateKeyResult, WebhookInfo
from app.security import mask_secret, require_admin, require_webhook_key

router = APIRouter(prefix="/api/webhook", tags=["webhook"])
log = get_logger("webhook")
crm_log = get_logger("crm")

INGEST_PATH = "/api/webhook/ingest"

EXAMPLE_PAYLOAD: dict[str, Any] = {
    "service_origin": "n8n",
    "batch_id": "lote-2026-001",
    "source_url": "https://empresa.com/contacto",
    "contacts": [
        {"email": "ventas@empresa.com", "phone": "+57 300 123 4567"},
        {"email": "soporte@empresa.com", "phone": None},
        {"email": None, "phone": "(601) 555 1234", "source_url": "https://empresa.com/sedes"},
    ],
}

EXAMPLE_RESPONSE: dict[str, Any] = {
    "status": "ok",
    "service_origin": "n8n",
    "batch_id": "lote-2026-001",
    "received": 3,
    "valid": 3,
    "invalid": 0,
    "saved": 2,
    "ignored_duplicates": 1,
    "suppressed": 0,
    "suppressed_by_reason": {},
    "dry_run": False,
}


def resolve_origin(raw: str | None) -> str:
    if not raw:
        return "custom_agent"
    value = re.sub(r"[\s\-]+", "_", raw.strip().lower())
    if value in WEBHOOK_ORIGINS:
        return value
    if value in ORIGIN_ALIASES:
        return ORIGIN_ALIASES[value]
    for origin in WEBHOOK_ORIGINS:
        if origin != "custom_agent" and value.startswith(origin):
            return origin
    return "custom_agent"


def _base_url(request: Request) -> str:
    return settings.public_base_url or str(request.base_url).rstrip("/")


@router.post(
    "/ingest",
    response_model=IngestResponse,
    summary="Recepción de contactos desde agentes externos (n8n, Dify, Make, Zapier, Coze, Botpress, Gemini)",
)
def ingest(
    payload: IngestPayload,
    _key: str = Depends(require_webhook_key),
    origin_query: str | None = Query(None, alias="service_origin"),
    origin_header: str | None = Header(None, alias="X-Service-Origin"),
) -> IngestResponse:
    raw_origin = payload.service_origin or origin_query or origin_header
    origin = resolve_origin(raw_origin)
    if raw_origin and origin == "custom_agent" and raw_origin.strip().lower() != "custom_agent":
        log.warning("service_origin desconocido '%s': se guarda como custom_agent", raw_origin)
    if len(payload.contacts) > settings.max_contacts_per_ingest:
        log.warning(
            "Ingesta rechazada de %s: %d contactos (máximo %d)",
            origin, len(payload.contacts), settings.max_contacts_per_ingest,
        )
        raise HTTPException(
            status.HTTP_413_CONTENT_TOO_LARGE if hasattr(status, "HTTP_413_CONTENT_TOO_LARGE") else 413,
            detail=f"Máximo {settings.max_contacts_per_ingest} contactos por solicitud",
        )
    batch_id = payload.batch_id or (
        f"{origin}-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(3)}"
    )
    raw_contacts = [c.model_dump() for c in payload.contacts]
    valid, invalid = normalize_contact_dicts(raw_contacts, payload.source_url)
    try:
        result = save_contacts(
            valid,
            service_origin=origin,
            batch_id=batch_id,
            default_source_url=payload.source_url,
            dry_run=payload.dry_run,
        )
    except SuppressionUnavailable as exc:
        log.error("Ingesta %s · lote %s rechazada: la lista de exclusión no está disponible", origin, batch_id)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="La lista de exclusión no está disponible: no se guardó nada, reintenta en unos segundos",
            headers={"Retry-After": "30"},
        ) from exc
    log.log(
        logging.INFO if valid or not raw_contacts else logging.WARNING,
        "%sIngesta %s · lote %s: %d recibidos, %d válidos, %d nuevos, %d duplicados, %d no válidos%s",
        "[dry_run] " if payload.dry_run else "",
        origin, batch_id, len(raw_contacts), len(valid), result.saved, result.ignored_duplicates, invalid,
        f", {result.suppressed} bloqueados por la lista de exclusión" if result.suppressed else "",
    )
    if result.suppressed:
        reasons = ", ".join(f"{count} {reason}" for reason, count in sorted(result.suppressed_by_reason.items()))
        crm_log.warning(
            "%sIngesta %s · lote %s: %d contacto(s) bloqueados por la lista de exclusión (%s)",
            "[dry_run] " if payload.dry_run else "", origin, batch_id, result.suppressed, reasons,
        )
        if not payload.dry_run:
            audit.record_now(
                "ingest.blocked",
                actor=Actor.webhook_key(f"webhook {origin}"),
                entity_type="ingest_batch",
                entity_id=batch_id,
                summary=f"{result.suppressed} contacto(s) de {origin} bloqueados por la lista de exclusión",
                details={
                    "service_origin": origin,
                    "batch_id": batch_id,
                    "received": len(raw_contacts),
                    "saved": result.saved,
                    "suppressed": result.suppressed,
                    "by_reason": result.suppressed_by_reason,
                },
            )
    return IngestResponse(
        status="ok",
        service_origin=origin,
        batch_id=batch_id,
        received=len(raw_contacts),
        valid=len(valid),
        invalid=invalid,
        saved=result.saved,
        ignored_duplicates=result.ignored_duplicates,
        suppressed=result.suppressed,
        suppressed_by_reason=result.suppressed_by_reason,
        dry_run=payload.dry_run,
    )


@router.get("/info", response_model=WebhookInfo, dependencies=[Depends(require_admin)], summary="Datos de conexión")
def webhook_info(request: Request) -> WebhookInfo:
    key = get_webhook_api_keys()[0]
    return WebhookInfo(
        method="POST",
        endpoint_path=INGEST_PATH,
        url=_base_url(request) + INGEST_PATH,
        header_name="X-API-Key",
        api_key=key,
        api_key_hint=mask_secret(key) or "",
        key_source="env" if webhook_key_from_env() else "file",
        allowed_origins=list(WEBHOOK_ORIGINS),
        max_contacts_per_ingest=settings.max_contacts_per_ingest,
        example_payload=EXAMPLE_PAYLOAD,
        example_response=EXAMPLE_RESPONSE,
    )


@router.post(
    "/rotate-key",
    response_model=RotateKeyResult,
    dependencies=[Depends(require_admin)],
    summary="Genera una nueva X-API-Key (solo si no está fijada por variable de entorno)",
)
def rotate_key() -> RotateKeyResult:
    try:
        key = rotate_webhook_key()
    except RuntimeError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    log.warning("Se generó una nueva X-API-Key: la anterior deja de funcionar")
    return RotateKeyResult(api_key=key, api_key_hint=mask_secret(key) or "")


def payload_json_schema() -> dict[str, Any]:
    contact = {
        "type": "object",
        "properties": {
            "email": {"type": ["string", "null"], "description": "Correo electrónico público"},
            "phone": {"type": ["string", "null"], "description": "Teléfono público (se normaliza a +dígitos)"},
            "source_url": {"type": ["string", "null"], "description": "URL donde se encontró el contacto"},
        },
    }
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "PublicityTonIngestPayload",
        "type": "object",
        "required": ["contacts"],
        "properties": {
            "service_origin": {"type": "string", "enum": list(WEBHOOK_ORIGINS)},
            "batch_id": {"type": ["string", "null"], "maxLength": 128},
            "source_url": {"type": ["string", "null"]},
            "dry_run": {"type": "boolean", "default": False},
            "contacts": {"type": "array", "maxItems": settings.max_contacts_per_ingest, "items": contact},
        },
    }


@router.get("/schema", summary="JSON Schema del payload del webhook (público)")
def webhook_schema() -> dict[str, Any]:
    return payload_json_schema()


@router.get("/openapi.json", summary="OpenAPI mínimo del webhook para importar como herramienta/acción de agentes")
def webhook_openapi(request: Request) -> dict[str, Any]:
    schema = payload_json_schema()
    schema.pop("$schema", None)
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "Publicity-Ton Webhook",
            "version": settings.version,
            "description": "Guarda correos y teléfonos públicos en la base de datos común de Publicity-Ton.",
        },
        "servers": [{"url": _base_url(request)}],
        "paths": {
            INGEST_PATH: {
                "post": {
                    "operationId": "saveContacts",
                    "summary": "Guardar contactos públicos (email/teléfono) en la base común",
                    "security": [{"ApiKeyAuth": []}],
                    "requestBody": {
                        "required": True,
                        "content": {"application/json": {"schema": schema, "example": EXAMPLE_PAYLOAD}},
                    },
                    "responses": {
                        "200": {
                            "description": "Resultado del guardado",
                            "content": {"application/json": {"example": EXAMPLE_RESPONSE}},
                        },
                        "401": {"description": "X-API-Key ausente o inválida"},
                    },
                }
            }
        },
        "components": {"securitySchemes": {"ApiKeyAuth": {"type": "apiKey", "in": "header", "name": "X-API-Key"}}},
    }
