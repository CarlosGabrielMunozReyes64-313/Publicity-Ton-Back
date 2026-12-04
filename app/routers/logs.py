"""Terminal en tiempo real: logs del backend por polling o Server-Sent Events."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Literal

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app.core.logbus import CATEGORIES, LEVELS, get_logger, logbus
from app.security import require_admin

router = APIRouter(prefix="/api/logs", tags=["logs"], dependencies=[Depends(require_admin)])
log = get_logger("server")

STREAM_MAX_SECONDS = 300  # el navegador reconecta solo (EventSource) usando Last-Event-ID
HEARTBEAT_SECONDS = 15


class LogEntry(BaseModel):
    id: int
    ts: str
    source: Literal["backend"]
    level: Literal["DEBUG", "INFO", "WARN", "ERROR"]
    category: str
    message: str
    logger: str | None = None


class LogPage(BaseModel):
    items: list[LogEntry]
    last_id: int
    buffer_size: int
    capacity: int
    categories: list[str]
    levels: list[str]
    subscribers: int


class ClearResult(BaseModel):
    cleared: int


def _split(value: str | None, allowed: tuple[str, ...]) -> set[str] | None:
    if not value:
        return None
    items = {part.strip() for part in value.split(",") if part.strip()}
    items = {i.upper() if allowed is LEVELS else i.lower() for i in items}
    if allowed is LEVELS:
        items = {"WARN" if i == "WARNING" else i for i in items}
    valid = items & set(allowed)
    return valid or None


@router.get("", response_model=LogPage, summary="Logs del backend (polling incremental con since_id)")
def list_logs(
    since_id: int = Query(0, ge=0, description="Devuelve solo entradas con id mayor"),
    limit: int = Query(500, ge=1, le=5000),
    level: str | None = Query(None, description="Niveles separados por coma: DEBUG,INFO,WARN,ERROR"),
    category: str | None = Query(None, description=f"Categorías separadas por coma: {', '.join(CATEGORIES)}"),
) -> LogPage:
    items = logbus.snapshot(
        since_id=since_id,
        limit=limit,
        levels=_split(level, LEVELS),
        categories=_split(category, CATEGORIES),
    )
    return LogPage(
        items=[LogEntry.model_validate(i) for i in items],
        last_id=logbus.last_id,
        buffer_size=logbus.size(),
        capacity=logbus.capacity,
        categories=list(CATEGORIES),
        levels=list(LEVELS),
        subscribers=logbus.subscriber_count,
    )


@router.delete("", response_model=ClearResult, summary="Limpia el buffer de logs del backend")
def clear_logs() -> ClearResult:
    removed = logbus.clear()
    log.info("Terminal del backend limpiada desde el panel (%d entradas eliminadas)", removed)
    return ClearResult(cleared=removed)


def _sse(entry: dict) -> str:
    return f"id: {entry['id']}\nevent: log\ndata: {json.dumps(entry, ensure_ascii=False)}\n\n"


@router.get(
    "/stream",
    summary="Stream de logs en tiempo real (Server-Sent Events)",
    response_class=StreamingResponse,
)
async def stream_logs(
    request: Request,
    since_id: int = Query(0, ge=0),
    backlog: int = Query(300, ge=0, le=2000, description="Entradas previas a enviar al conectar"),
    last_event_id: str | None = Header(None, alias="Last-Event-ID"),
) -> StreamingResponse:
    start_after = since_id
    if last_event_id and last_event_id.isdigit():
        start_after = max(start_after, int(last_event_id))

    queue = logbus.subscribe()  # se suscribe antes de leer el historial: no se pierde nada

    async def events():
        try:
            yield "retry: 3000\n\n"
            last = start_after
            previous = logbus.snapshot(since_id=start_after, limit=backlog) if backlog else []
            for entry in previous:
                last = entry["id"]
                yield _sse(entry)
            opened = time.monotonic()
            while time.monotonic() - opened < STREAM_MAX_SECONDS:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=HEARTBEAT_SECONDS)
                except asyncio.TimeoutError:
                    if await request.is_disconnected():
                        break
                    yield ": ping\n\n"
                    continue
                if logbus.is_close(item):
                    break
                if item.get("type") == "clear":
                    yield f"event: clear\ndata: {json.dumps(item)}\n\n"
                    continue
                if item["id"] <= last:
                    continue
                last = item["id"]
                yield _sse(item)
        finally:
            logbus.unsubscribe(queue)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )
