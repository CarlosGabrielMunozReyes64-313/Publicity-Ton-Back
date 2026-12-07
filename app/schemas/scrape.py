from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from app.config import settings

JobStatus = Literal["idle", "running", "stopping", "completed", "stopped", "exhausted", "failed"]
ItemState = Literal["queued", "fetching", "extracting", "done", "failed", "requeued", "delegated", "suppressed"]
RotationMode = Literal["round_robin", "sticky"]


class ScrapeStartRequest(BaseModel):
    urls: list[str] | str = Field(description="Lista de URLs o texto con una URL por línea")
    batch_size: int = Field(default=10, ge=1, le=50, description="Tareas/agentes concurrentes por lote")
    use_ai: bool = Field(default=True, description="Usar los servicios/agentes configurados para validar")
    fallback_to_regex: bool = Field(
        default=True, description="Si no quedan servicios disponibles, continuar solo con regex"
    )
    respect_robots_txt: bool | None = Field(default=None, description="None = valor del servidor")
    rotation_mode: RotationMode = Field(
        default="round_robin",
        description="round_robin: cada lote pasa al siguiente servicio; sticky: mismo servicio hasta agotarse",
    )
    service_ids: list[int] | None = Field(default=None, description="Limitar a estos servicios (None = todos)")

    @field_validator("batch_size")
    @classmethod
    def _limit_batch(cls, value: int) -> int:
        return min(value, settings.max_batch_size)


class ServiceRef(BaseModel):
    id: int | None
    name: str
    service_type: str
    model_name: str | None = None


class BatchItem(BaseModel):
    url: str
    state: ItemState
    found: int = 0
    saved: int = 0
    duplicates: int = 0
    suppressed: int = 0
    error: str | None = None


class CurrentBatch(BaseModel):
    batch_id: str
    number: int
    size: int
    service: ServiceRef
    started_at: datetime
    items: list[BatchItem]


class RotationEvent(BaseModel):
    at: datetime
    batch_number: int
    kind: Literal["turn", "auto"]
    from_service: ServiceRef | None
    to_service: ServiceRef | None
    reason: str


class ServiceUsage(BaseModel):
    service: ServiceRef
    batches: int = 0
    urls: int = 0
    contacts_saved: int = 0
    errors: int = 0


class UrlResult(BaseModel):
    url: str
    status: Literal["done", "failed", "delegated", "suppressed"]
    service_name: str | None
    extractor: str | None
    found: int
    saved: int
    duplicates: int
    suppressed: int = Field(default=0, description="Contactos no guardados por la lista de exclusión")
    error: str | None
    finished_at: datetime


class LogEvent(BaseModel):
    at: datetime
    level: Literal["info", "warning", "error", "success"]
    message: str


class JobSettings(BaseModel):
    batch_size: int
    use_ai: bool
    fallback_to_regex: bool
    respect_robots_txt: bool
    rotation_mode: RotationMode
    service_ids: list[int] | None


class ScrapeStatus(BaseModel):
    job_id: str | None
    status: JobStatus
    message: str | None
    is_running: bool
    started_at: datetime | None
    finished_at: datetime | None
    elapsed_seconds: float
    settings: JobSettings | None
    total: int
    pending: int
    in_progress: int
    processed: int
    failed: int
    delegated: int
    progress: float
    contacts_found: int
    saved: int
    ignored_duplicates: int
    suppressed: int = Field(default=0, description="Contactos bloqueados por la lista de exclusión")
    suppressed_urls: int = Field(default=0, description="URLs omitidas: empresa dada de baja por NIT")
    suppressed_by_reason: dict[str, int] = Field(default_factory=dict)
    batch_number: int
    current_service: ServiceRef | None
    current_batch: CurrentBatch | None
    rotations_count: int
    turn_changes: int
    rotations: list[RotationEvent]
    service_usage: list[ServiceUsage]
    recent_results: list[UrlResult]
    events: list[LogEvent]
    pending_preview: list[str]


class ScrapeStartResponse(BaseModel):
    accepted: int
    discarded: int
    status: ScrapeStatus


class PendingUrls(BaseModel):
    job_id: str | None
    urls: list[str]
