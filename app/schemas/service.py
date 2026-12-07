from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.constants import ServiceType


def _clean_optional(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


class ServiceBase(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    service_type: ServiceType
    endpoint_url: str | None = Field(default=None, max_length=1024)
    model_name: str | None = Field(default=None, max_length=255)
    batch_size: int = Field(default=10, ge=1, le=50)
    is_active: bool = True
    priority: int = Field(default=0, ge=0, le=1000)

    @field_validator("name")
    @classmethod
    def _strip_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("El nombre es obligatorio")
        return value

    @field_validator("endpoint_url", "model_name", mode="before")
    @classmethod
    def _strip_optional(cls, value):
        return _clean_optional(value) if isinstance(value, str) or value is None else value


class ServiceCreate(ServiceBase):
    api_key: str | None = Field(default=None, max_length=1024)

    @field_validator("api_key", mode="before")
    @classmethod
    def _strip_key(cls, value):
        return _clean_optional(value) if isinstance(value, str) or value is None else value


class ServiceTestConfig(ServiceCreate):
    """Configuración a probar sin guardarla. Con `service_id` se reutiliza la clave guardada."""

    name: str = Field(default="Prueba de conexión", min_length=1, max_length=120)
    service_id: int | None = Field(default=None, description="Servicio existente cuya api_key se reutiliza si no se envía")


class ServiceUpdate(BaseModel):
    """Actualización parcial. `api_key`: omitido/null = conservar, "" = borrar."""

    name: str | None = Field(default=None, min_length=1, max_length=120)
    service_type: ServiceType | None = None
    endpoint_url: str | None = Field(default=None, max_length=1024)
    api_key: str | None = Field(default=None, max_length=1024)
    model_name: str | None = Field(default=None, max_length=255)
    batch_size: int | None = Field(default=None, ge=1, le=50)
    is_active: bool | None = None
    priority: int | None = Field(default=None, ge=0, le=1000)


class ServiceToggle(BaseModel):
    is_active: bool | None = None


class ServiceOut(BaseModel):
    id: int
    name: str
    service_type: ServiceType
    endpoint_url: str | None
    effective_endpoint: str | None
    model_name: str | None
    batch_size: int
    is_active: bool
    daily_limit_reached: bool
    requests_count: int
    total_requests: int
    priority: int
    consecutive_failures: int
    last_error: str | None
    last_used_at: datetime | None
    limit_reached_at: datetime | None
    created_at: datetime
    updated_at: datetime
    has_api_key: bool
    api_key_masked: str | None
    status: Literal["active", "inactive", "exhausted"]


class ServiceTestResult(BaseModel):
    ok: bool
    service_id: int | None
    service_type: ServiceType
    status: Literal["ok", "delegated", "exhausted", "error"]
    message: str
    latency_ms: int
    contacts: list[dict]
    raw_preview: str | None = None


class BulkResetResult(BaseModel):
    reset: int


# --------------------------------------------------------------------------- #
# Exportar / importar la configuración de los agentes
# --------------------------------------------------------------------------- #
EXPORT_FORMAT = "publicity-ton/agent-services"
EXPORT_VERSION = 1
MAX_IMPORT_SERVICES = 200


class ServiceExportItem(ServiceCreate):
    """Un agente tal como se guarda en el archivo (sin contadores ni estado de cuota)."""

    model_config = ConfigDict(extra="ignore")


class ServiceExport(BaseModel):
    format: str = EXPORT_FORMAT
    version: int = EXPORT_VERSION
    exported_at: datetime
    includes_api_keys: bool
    services: list[ServiceExportItem]


class ServiceImportIn(BaseModel):
    """Acepta el archivo exportado tal cual (los campos extra, como `connection`, se ignoran).

    - `merge` (por defecto): crea los agentes que faltan y actualiza los que ya existen.
      Un agente existente se reconoce por tipo + nombre (o, si cambió de nombre, por tipo + clave).
      Si el archivo no trae la clave de un agente existente, se conserva la guardada.
    - `replace`: igual que `merge` y además elimina los agentes que no están en el archivo.
    - `dry_run`: calcula el resultado sin guardar nada.
    """

    model_config = ConfigDict(extra="ignore")

    format: str | None = None
    version: int | None = None
    services: list[ServiceExportItem] = Field(max_length=MAX_IMPORT_SERVICES)
    mode: Literal["merge", "replace"] = "merge"
    dry_run: bool = False

    @field_validator("format")
    @classmethod
    def _check_format(cls, value: str | None) -> str | None:
        if value is not None and value != EXPORT_FORMAT:
            raise ValueError(f"El archivo no es una exportación de agentes de Publicity-Ton ({EXPORT_FORMAT})")
        return value

    @field_validator("version")
    @classmethod
    def _check_version(cls, value: int | None) -> int | None:
        if value is not None and value > EXPORT_VERSION:
            raise ValueError(f"El archivo es de una versión más nueva ({value}); actualiza el backend")
        return value


class ServiceImportItem(BaseModel):
    name: str
    service_type: ServiceType
    action: Literal["created", "updated", "unchanged", "deleted"]
    id: int | None = None
    changes: list[str] = Field(default_factory=list)


class ServiceImportResult(BaseModel):
    mode: Literal["merge", "replace"]
    dry_run: bool
    created: int
    updated: int
    unchanged: int
    deleted: int
    items: list[ServiceImportItem]
