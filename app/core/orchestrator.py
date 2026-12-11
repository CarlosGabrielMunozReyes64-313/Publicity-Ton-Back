"""ScraperOrchestrator: cola de URLs + rotación de 10 en 10 por servicio con fallback automático.

Flujo por lote:
1. Se elige el servicio en turno (activo, sin límite diario alcanzado, ordenado por prioridad e id).
2. Se toman N URLs de la cola (N = min(batch_size del trabajo, batch_size del servicio); por defecto 10)
   y se procesan como N tareas concurrentes con asyncio.
3. Cada tarea descarga el HTML público (httpx), lo limpia (BeautifulSoup4), pre-extrae con regex y
   solicita al servicio la extracción/validación en JSON estricto {"contacts": [...]}.
4. Si el servicio responde 429 / 401 / 403 (o falla repetidamente) se marca como agotado
   (`daily_limit_reached = True`) y las URLs pendientes del lote vuelven al frente de la cola para el
   siguiente servicio disponible: no se pierde ninguna URL.
5. Cumplimiento (módulo CRM): las URLs de empresas que se dieron de baja por NIT no se descargan
   (estado `suppressed`) y los contactos excluidos no se guardan (`save_contacts` consulta la
   lista de exclusión). Ambos se cuentan en el estado del trabajo y quedan en la auditoría.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

from sqlalchemy import or_, select, update

from app.config import settings
from app.constants import INTERNAL_ORIGIN, REGEX_EXTRACTOR
from app.core.classify import classify_page
from app.core.extractor import PageData, build_ai_context
from app.core.fetcher import PageFetcher, build_fetch_client
from app.core.logbus import get_logger
from app.core.normalizer import NormalizedContact, normalize_contact_dicts, split_url_text
from app.core.providers import (
    ExtractionTask,
    ProviderError,
    ServiceExhaustedError,
    ServiceSnapshot,
    build_ai_client,
    run_provider,
)
from app.core.quota import refresh_daily_limits, today_key
from app.core.storage import save_contacts
from app.crm import audit
from app.crm.audit import Actor
from app.crm.guard import SuppressionUnavailable, url_blocked_domain
from app.database import SessionLocal
from app.models import AgentService

_COUNTER_LOCK = threading.Lock()

_LOG_LEVELS = {"info": logging.INFO, "success": logging.INFO, "warning": logging.WARNING, "error": logging.ERROR}
_loggers = {name: get_logger(name) for name in ("orchestrator", "rotation", "fallback", "crm")}

REGEX_SERVICE = ServiceSnapshot(
    id=0, name="Extractor regex interno", service_type=REGEX_EXTRACTOR,
    endpoint_url=None, api_key=None, model_name=None, batch_size=10,
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _ref(service: ServiceSnapshot | None) -> dict[str, Any] | None:
    if service is None:
        return None
    return {
        "id": service.id or None,
        "name": service.name,
        "service_type": service.service_type,
        "model_name": service.model_name,
    }


class JobAlreadyRunningError(RuntimeError):
    pass


@dataclass
class UrlItem:
    url: str
    attempts: int = 0


@dataclass
class BatchItemState:
    url: str
    state: str = "queued"
    found: int = 0
    saved: int = 0
    duplicates: int = 0
    suppressed: int = 0
    error: str | None = None


@dataclass
class UrlOutcome:
    kind: Literal["done", "failed", "delegated", "suppressed", "requeue_front", "requeue_back"]
    item: UrlItem


@dataclass
class JobState:
    job_id: str
    batch_size: int
    use_ai: bool
    fallback_to_regex: bool
    respect_robots_txt: bool
    rotation_mode: str
    service_ids: list[int] | None
    queue: deque[UrlItem]
    total: int
    status: str = "running"
    message: str | None = None
    started_at: datetime = field(default_factory=_now)
    finished_at: datetime | None = None
    processed: int = 0
    failed: int = 0
    delegated: int = 0
    contacts_found: int = 0
    saved: int = 0
    ignored_duplicates: int = 0
    suppressed: int = 0  # contactos bloqueados por la lista de exclusión
    suppressed_urls: int = 0  # URLs omitidas: dominio de una empresa dada de baja por NIT
    suppressed_by_reason: dict[str, int] = field(default_factory=dict)
    batch_number: int = 0
    current_service: ServiceSnapshot | None = None
    current_batch: dict[str, Any] | None = None
    batch_items: dict[str, BatchItemState] = field(default_factory=dict)
    last_service_key: tuple[int, int] | None = None
    last_service: ServiceSnapshot | None = None
    auto_rotated_from: int | None = None
    rotations_count: int = 0
    turn_changes: int = 0
    rotations: deque = field(default_factory=lambda: deque(maxlen=100))
    usage: dict[int, dict[str, Any]] = field(default_factory=dict)
    recent_results: deque = field(default_factory=lambda: deque(maxlen=50))
    events: deque = field(default_factory=lambda: deque(maxlen=200))
    page_cache: dict[str, PageData] = field(default_factory=dict)

    def log(self, message: str, level: str = "info", category: str = "orchestrator") -> None:
        """Evento del trabajo: se muestra en el monitor y se envía a la terminal en tiempo real."""
        self.events.append({"at": _now(), "level": level, "message": message})
        _loggers.get(category, _loggers["orchestrator"]).log(
            _LOG_LEVELS.get(level, logging.INFO), "[%s] %s", self.job_id, message
        )


class ScraperOrchestrator:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self._job: JobState | None = None
        self._stop_event = asyncio.Event()

    # ------------------------------------------------------------------ API
    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(
        self,
        urls: list[str] | str,
        *,
        batch_size: int = 10,
        use_ai: bool = True,
        fallback_to_regex: bool = True,
        respect_robots_txt: bool | None = None,
        rotation_mode: str = "round_robin",
        service_ids: list[int] | None = None,
    ) -> tuple[int, int]:
        async with self._lock:
            if self.is_running:
                raise JobAlreadyRunningError("Ya hay un trabajo de scraping en ejecución")
            raw_count = len(urls) if isinstance(urls, list) else len([u for u in urls.split() if u.strip()])
            normalized = split_url_text(urls)
            if not normalized:
                raise ValueError("No se recibió ninguna URL válida (http/https)")
            if len(normalized) > settings.max_urls_per_job:
                raise ValueError(f"Máximo {settings.max_urls_per_job} URLs por trabajo")
            job = JobState(
                job_id=uuid.uuid4().hex[:12],
                batch_size=max(1, min(batch_size, settings.max_batch_size)),
                use_ai=use_ai,
                fallback_to_regex=fallback_to_regex,
                respect_robots_txt=settings.respect_robots_txt if respect_robots_txt is None else respect_robots_txt,
                rotation_mode=rotation_mode,
                service_ids=service_ids or None,
                queue=deque(UrlItem(url=u) for u in normalized),
                total=len(normalized),
            )
            job.log(f"Trabajo {job.job_id} iniciado con {job.total} URLs (lotes de {job.batch_size})", "info")
            self._job = job
            self._stop_event = asyncio.Event()
            self._task = asyncio.create_task(self._run(job), name=f"scrape-{job.job_id}")
            return len(normalized), max(0, raw_count - len(normalized))

    async def stop(self) -> bool:
        if not self.is_running or self._job is None:
            return False
        self._stop_event.set()
        self._job.status = "stopping"
        self._job.log("Detención solicitada: se termina el lote en curso", "warning")
        return True

    async def shutdown(self) -> None:
        if self.is_running:
            self._stop_event.set()
            assert self._task is not None
            try:
                await asyncio.wait_for(asyncio.shield(self._task), timeout=10)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()

    # --------------------------------------------------------------- estado
    def status(self) -> dict[str, Any]:
        job = self._job
        if job is None:
            return {
                "job_id": None, "status": "idle", "message": None, "is_running": False,
                "started_at": None, "finished_at": None, "elapsed_seconds": 0.0, "settings": None,
                "total": 0, "pending": 0, "in_progress": 0, "processed": 0, "failed": 0, "delegated": 0,
                "progress": 0.0, "contacts_found": 0, "saved": 0, "ignored_duplicates": 0, "batch_number": 0,
                "suppressed": 0, "suppressed_urls": 0, "suppressed_by_reason": {},
                "current_service": None, "current_batch": None, "rotations_count": 0, "turn_changes": 0,
                "rotations": [], "service_usage": [], "recent_results": [], "events": [], "pending_preview": [],
            }
        finished = job.processed + job.failed + job.delegated + job.suppressed_urls
        in_progress = sum(1 for s in job.batch_items.values() if s.state in ("queued", "fetching", "extracting"))
        end = job.finished_at or _now()
        current_batch = None
        if job.current_batch is not None:
            current_batch = {
                **job.current_batch,
                "items": [vars(s).copy() for s in job.batch_items.values()],
            }
        return {
            "job_id": job.job_id,
            "status": job.status,
            "message": job.message,
            "is_running": self.is_running,
            "started_at": job.started_at,
            "finished_at": job.finished_at,
            "elapsed_seconds": round((end - job.started_at).total_seconds(), 1),
            "settings": {
                "batch_size": job.batch_size,
                "use_ai": job.use_ai,
                "fallback_to_regex": job.fallback_to_regex,
                "respect_robots_txt": job.respect_robots_txt,
                "rotation_mode": job.rotation_mode,
                "service_ids": job.service_ids,
            },
            "total": job.total,
            "pending": max(0, job.total - finished),
            "in_progress": in_progress if self.is_running else 0,
            "processed": job.processed,
            "failed": job.failed,
            "delegated": job.delegated,
            "progress": round(100.0 * finished / job.total, 1) if job.total else 0.0,
            "contacts_found": job.contacts_found,
            "saved": job.saved,
            "ignored_duplicates": job.ignored_duplicates,
            "suppressed": job.suppressed,
            "suppressed_urls": job.suppressed_urls,
            "suppressed_by_reason": dict(job.suppressed_by_reason),
            "batch_number": job.batch_number,
            "current_service": _ref(job.current_service) if self.is_running else None,
            "current_batch": current_batch if self.is_running else None,
            "rotations_count": job.rotations_count,
            "turn_changes": job.turn_changes,
            "rotations": list(reversed(job.rotations)),
            "service_usage": list(job.usage.values()),
            "recent_results": list(reversed(job.recent_results)),
            "events": list(reversed(job.events)),
            "pending_preview": [item.url for item in list(job.queue)[:15]],
        }

    def pending_urls(self) -> dict[str, Any]:
        job = self._job
        if job is None:
            return {"job_id": None, "urls": []}
        return {"job_id": job.job_id, "urls": [item.url for item in job.queue]}

    # ---------------------------------------------------------- servicios DB
    def _pick_service(self, job: JobState) -> ServiceSnapshot | None:
        with SessionLocal() as db:
            refresh_daily_limits(db)
            stmt = select(AgentService).where(
                AgentService.is_active.is_(True), AgentService.daily_limit_reached.is_(False)
            )
            if job.service_ids:
                stmt = stmt.where(AgentService.id.in_(job.service_ids))
            rows = db.execute(stmt.order_by(AgentService.priority, AgentService.id)).scalars().all()
            if not rows:
                return None
            chosen = rows[0]
            if job.last_service_key is not None:
                if job.rotation_mode == "sticky":
                    same = [r for r in rows if (r.priority, r.id) == job.last_service_key]
                    if same:
                        chosen = same[0]
                    else:
                        after = [r for r in rows if (r.priority, r.id) > job.last_service_key]
                        chosen = after[0] if after else rows[0]
                else:
                    after = [r for r in rows if (r.priority, r.id) > job.last_service_key]
                    chosen = after[0] if after else rows[0]
            return ServiceSnapshot(
                id=chosen.id, name=chosen.name, service_type=chosen.service_type,
                endpoint_url=chosen.endpoint_url, api_key=chosen.api_key, model_name=chosen.model_name,
                batch_size=chosen.batch_size or settings.default_batch_size, priority=chosen.priority,
            )

    @staticmethod
    def _record_call(service_id: int, *, success: bool, error: str | None = None) -> int:
        """Actualiza contadores del servicio de forma atómica. Devuelve los fallos consecutivos."""
        with _COUNTER_LOCK, SessionLocal() as db:
            today = today_key()
            db.execute(
                update(AgentService)
                .where(AgentService.id == service_id, or_(AgentService.quota_date.is_(None), AgentService.quota_date != today))
                .values(quota_date=today, requests_count=0)
            )
            values: dict[str, Any] = {
                "requests_count": AgentService.requests_count + 1,
                "total_requests": AgentService.total_requests + 1,
                "last_used_at": _now(),
            }
            if success:
                values["consecutive_failures"] = 0
            else:
                values["consecutive_failures"] = AgentService.consecutive_failures + 1
                values["last_error"] = (error or "")[:1000]
            db.execute(update(AgentService).where(AgentService.id == service_id).values(**values))
            db.commit()
            failures = db.scalar(select(AgentService.consecutive_failures).where(AgentService.id == service_id))
            return int(failures or 0)

    @staticmethod
    def _mark_exhausted(service_id: int, reason: str) -> None:
        with SessionLocal() as db:
            svc = db.get(AgentService, service_id)
            if svc is None:
                return
            svc.daily_limit_reached = True
            svc.limit_reached_at = _now()
            svc.last_error = reason[:1000]
            db.commit()

    # ------------------------------------------------------------ ejecución
    async def _run(self, job: JobState) -> None:
        fetch_client = build_fetch_client()
        ai_client = build_ai_client()
        fetcher = PageFetcher(fetch_client, respect_robots=job.respect_robots_txt)
        regex_notice_sent = False
        try:
            while job.queue and not self._stop_event.is_set():
                service: ServiceSnapshot | None = None
                if job.use_ai:
                    service = await asyncio.to_thread(self._pick_service, job)
                    if service is None:
                        if not job.fallback_to_regex:
                            job.status = "exhausted"
                            job.message = "No hay servicios activos disponibles (todos agotados o inactivos)."
                            job.log(job.message + " URLs pendientes conservadas en la cola.", "error")
                            break
                        if not regex_notice_sent:
                            job.log(
                                "Sin servicios disponibles: se continúa con el extractor regex interno",
                                "warning",
                                "fallback",
                            )
                            regex_notice_sent = True
                active = service or REGEX_SERVICE

                # Registro de cambios de turno (las rotaciones automáticas ya quedaron registradas)
                if (
                    job.last_service is not None
                    and job.last_service.id != active.id
                    and job.last_service.id != job.auto_rotated_from
                ):
                    job.turn_changes += 1
                    reason = "Turno rotativo" if job.rotation_mode == "round_robin" else "Cambio de servicio"
                    job.rotations.append({
                        "at": _now(), "batch_number": job.batch_number + 1, "kind": "turn",
                        "from_service": _ref(job.last_service), "to_service": _ref(active),
                        "reason": reason,
                    })
                    _loggers["rotation"].info(
                        "[%s] %s: %s → %s", job.job_id, reason, job.last_service.name, active.name
                    )

                size = min(job.batch_size, active.batch_size or job.batch_size)
                items = [job.queue.popleft() for _ in range(min(size, len(job.queue)))]
                job.batch_number += 1
                batch_id = f"{job.job_id}-b{job.batch_number:04d}"
                job.current_service = active
                job.batch_items = {it.url: BatchItemState(url=it.url) for it in items}
                job.current_batch = {
                    "batch_id": batch_id, "number": job.batch_number, "size": len(items),
                    "service": _ref(active), "started_at": _now(),
                }
                usage = job.usage.setdefault(active.id, {
                    "service": _ref(active), "batches": 0, "urls": 0, "contacts_saved": 0, "errors": 0,
                })
                usage["batches"] += 1
                job.log(
                    f"Lote #{job.batch_number} ({len(items)} URLs) → {active.name} [{active.service_type}]",
                    "info",
                    "rotation",
                )

                exhausted = asyncio.Event()
                exhaust_reason: dict[str, str] = {}
                outcomes = await asyncio.gather(
                    *(self._process_url(job, it, active, service is not None, batch_id, fetcher, ai_client,
                                        exhausted, exhaust_reason, usage) for it in items),
                    return_exceptions=True,
                )

                front: list[UrlItem] = []
                back: list[UrlItem] = []
                for it, outcome in zip(items, outcomes):
                    if isinstance(outcome, BaseException):
                        _loggers["orchestrator"].error(
                            "[%s] Error interno procesando %s: %r", job.job_id, it.url, outcome
                        )
                        job.failed += 1
                        self._push_result(job, it.url, "failed", active, None, 0, 0, 0, f"Error interno: {outcome}")
                        continue
                    if outcome.kind == "requeue_front":
                        front.append(outcome.item)
                    elif outcome.kind == "requeue_back":
                        back.append(outcome.item)
                for it in reversed(front):
                    job.queue.appendleft(it)
                job.queue.extend(back)

                if exhausted.is_set() and service is not None:
                    reason = exhaust_reason.get("reason", "Límite alcanzado")
                    await asyncio.to_thread(self._mark_exhausted, service.id, reason)
                    job.rotations_count += 1
                    next_service = await asyncio.to_thread(self._peek_next, job, service)
                    job.rotations.append({
                        "at": _now(), "batch_number": job.batch_number, "kind": "auto",
                        "from_service": _ref(service),
                        "to_service": _ref(next_service) if next_service else (
                            _ref(REGEX_SERVICE) if job.fallback_to_regex else None),
                        "reason": reason,
                    })
                    target = next_service.name if next_service else (
                        REGEX_SERVICE.name if job.fallback_to_regex else "ninguno (cola en pausa)")
                    job.log(
                        f"{service.name} marcado como agotado ({reason}). {len(front)} URLs reasignadas → {target}.",
                        "warning",
                        "rotation",
                    )

                job.auto_rotated_from = service.id if (exhausted.is_set() and service is not None) else None
                job.last_service = active
                if service is not None:
                    job.last_service_key = (service.priority, service.id)

            if job.status not in ("exhausted",):
                if self._stop_event.is_set() and job.queue:
                    job.status = "stopped"
                    job.message = f"Detenido manualmente. {len(job.queue)} URLs quedaron pendientes."
                    job.log(job.message, "warning")
                else:
                    job.status = "completed"
                    job.message = (
                        f"Completado: {job.processed} procesadas, {job.failed} fallidas, "
                        f"{job.delegated} delegadas, {job.saved} contactos nuevos."
                    )
                    if job.suppressed or job.suppressed_urls:
                        job.message += (
                            f" Lista de exclusión: {job.suppressed} contacto(s) bloqueados, "
                            f"{job.suppressed_urls} URL(s) omitidas."
                        )
                    job.log(job.message, "success")
        except Exception as exc:  # pragma: no cover - defensivo
            job.status = "failed"
            job.message = f"Error inesperado del orquestador: {exc}"
            job.log(job.message, "error")
        finally:
            job.finished_at = _now()
            job.current_batch = None
            job.batch_items = {}
            job.page_cache.clear()
            await fetch_client.aclose()
            await ai_client.aclose()
            if job.suppressed or job.suppressed_urls:
                await asyncio.to_thread(
                    audit.record_now,
                    "scrape.blocked",
                    actor=Actor.system("motor de scraping"),
                    entity_type="scrape_job",
                    entity_id=job.job_id,
                    summary=(
                        f"Trabajo {job.job_id}: {job.suppressed} contacto(s) bloqueados y "
                        f"{job.suppressed_urls} URL(s) omitidas por la lista de exclusión"
                    ),
                    details={
                        "job_id": job.job_id,
                        "suppressed": job.suppressed,
                        "suppressed_urls": job.suppressed_urls,
                        "by_reason": dict(job.suppressed_by_reason),
                    },
                )

    def _peek_next(self, job: JobState, current: ServiceSnapshot) -> ServiceSnapshot | None:
        saved_key = job.last_service_key
        job.last_service_key = (current.priority, current.id)
        try:
            return self._pick_service(job)
        finally:
            job.last_service_key = saved_key

    def _push_result(
        self, job: JobState, url: str, status: str, service: ServiceSnapshot | None, extractor: str | None,
        found: int, saved: int, duplicates: int, error: str | None, suppressed: int = 0,
    ) -> None:
        job.recent_results.append({
            "url": url, "status": status, "service_name": service.name if service else None,
            "extractor": extractor, "found": found, "saved": saved, "duplicates": duplicates,
            "suppressed": suppressed, "error": error, "finished_at": _now(),
        })

    def _skip_suppressed_url(self, job: JobState, item: UrlItem, state: BatchItemState, url: str, domain: str) -> UrlOutcome:
        message = f"Omitida: {domain} pertenece a una empresa en la lista de exclusión (baja por NIT)"
        state.state = "suppressed"
        state.error = message
        job.suppressed_urls += 1
        job.suppressed_by_reason["company_domain_url"] = job.suppressed_by_reason.get("company_domain_url", 0) + 1
        job.page_cache.pop(item.url, None)
        self._push_result(job, url, "suppressed", None, None, 0, 0, 0, message)
        _loggers["crm"].warning("[%s] ⊘ %s: %s", job.job_id, url, message)
        return UrlOutcome("suppressed", item)

    def _fail_compliance(self, job: JobState, item: UrlItem, state: BatchItemState, service: ServiceSnapshot | None) -> UrlOutcome:
        message = "La lista de exclusión no está disponible: no se guardó nada de esta URL"
        state.state = "failed"
        state.error = message
        job.failed += 1
        job.page_cache.pop(item.url, None)
        self._push_result(job, item.url, "failed", service, None, 0, 0, 0, message)
        _loggers["crm"].error("[%s] ✗ %s: %s", job.job_id, item.url, message)
        return UrlOutcome("failed", item)

    def _verify(self, page: PageData, contacts: list[NormalizedContact]) -> list[NormalizedContact]:
        """Descarta datos que no aparecen en la página (evita alucinaciones del modelo)."""
        verified: list[NormalizedContact] = []
        for c in contacts:
            email = c.email if c.email and page.contains_email(c.email) else None
            phone = c.phone if c.phone and page.contains_phone(c.phone) else None
            if email or phone:
                verified.append(NormalizedContact(email=email, phone=phone, source_url=c.source_url or page.final_url))
        return verified

    async def _process_url(
        self, job: JobState, item: UrlItem, service: ServiceSnapshot, use_ai: bool, batch_id: str,
        fetcher: PageFetcher, ai_client, exhausted: asyncio.Event, exhaust_reason: dict[str, str],
        usage: dict[str, Any],
    ) -> UrlOutcome:
        state = job.batch_items[item.url]

        # 0) Cumplimiento: dominio de una empresa que se dio de baja por NIT → no se descarga
        try:
            blocked_domain = await asyncio.to_thread(url_blocked_domain, item.url)
        except SuppressionUnavailable:
            return self._fail_compliance(job, item, state, service)
        if blocked_domain:
            return self._skip_suppressed_url(job, item, state, item.url, blocked_domain)

        # 1) Descarga + limpieza (con caché para URLs reasignadas)
        page = job.page_cache.get(item.url)
        if page is None:
            state.state = "fetching"
            result = await fetcher.fetch(item.url)
            if not result.ok or result.page is None:
                state.state = "failed"
                state.error = result.error
                job.failed += 1
                usage["errors"] += 1
                self._push_result(job, item.url, "failed", service, None, 0, 0, 0, result.error)
                _loggers["orchestrator"].warning("[%s] ✗ %s: %s", job.job_id, item.url, result.error)
                return UrlOutcome("failed", item)
            page = result.page
            job.page_cache[item.url] = page
            if page.final_url and page.final_url != item.url:
                # La redirección puede llevar al dominio de una empresa excluida
                try:
                    redirected_block = await asyncio.to_thread(url_blocked_domain, page.final_url)
                except SuppressionUnavailable:
                    return self._fail_compliance(job, item, state, service)
                if redirected_block:
                    return self._skip_suppressed_url(job, item, state, page.final_url, redirected_block)

        contacts: list[NormalizedContact]
        extractor: str

        # 2) Extracción
        if not use_ai:
            contacts = page.regex_contacts()
            extractor = REGEX_EXTRACTOR
        elif settings.skip_ai_without_candidates and not page.has_candidates:
            contacts = []
            extractor = service.service_type
        else:
            if exhausted.is_set() or self._stop_event.is_set():
                state.state = "requeued"
                return UrlOutcome("requeue_front", item)
            state.state = "extracting"
            task = ExtractionTask(
                url=page.final_url, title=page.title,
                content=build_ai_context(page, settings.max_content_chars),
                candidate_emails=page.emails, candidate_phones=page.phones_loose,
                job_id=job.job_id, batch_id=batch_id, task_id=uuid.uuid4().hex[:12],
            )
            try:
                provider_result = await run_provider(ai_client, service, task)
                await asyncio.to_thread(self._record_call, service.id, success=True)
            except ServiceExhaustedError as exc:
                await asyncio.to_thread(self._record_call, service.id, success=False, error=str(exc))
                if not exhausted.is_set():
                    _loggers["rotation"].warning(
                        "[%s] %s respondió límite/autenticación (%s): se rota el lote al siguiente servicio",
                        job.job_id, service.name, exc.reason,
                    )
                exhaust_reason.setdefault("reason", f"{exc.reason}: {str(exc)[:200]}")
                exhausted.set()
                state.state = "requeued"
                state.error = str(exc)[:200]
                return UrlOutcome("requeue_front", item)
            except ProviderError as exc:
                failures = await asyncio.to_thread(self._record_call, service.id, success=False, error=str(exc))
                usage["errors"] += 1
                _loggers["fallback"].warning(
                    "[%s] %s falló en %s (fallo %d/%d, intento %d): %s",
                    job.job_id, service.name, item.url, failures, settings.max_service_failures,
                    item.attempts + 1, str(exc)[:240],
                )
                if failures >= settings.max_service_failures:
                    exhaust_reason.setdefault("reason", f"fallos_repetidos ({failures}): {str(exc)[:200]}")
                    exhausted.set()
                    state.state = "requeued"
                    state.error = str(exc)[:200]
                    return UrlOutcome("requeue_front", item)
                item.attempts += 1
                if item.attempts < settings.max_url_attempts:
                    state.state = "requeued"
                    state.error = str(exc)[:200]
                    _loggers["fallback"].info("[%s] %s vuelve a la cola para otro intento", job.job_id, item.url)
                    return UrlOutcome("requeue_back", item)
                if job.fallback_to_regex:
                    contacts = page.regex_contacts()
                    extractor = REGEX_EXTRACTOR
                    _loggers["fallback"].warning(
                        "[%s] %s: intentos de IA agotados, se usa el extractor regex interno", job.job_id, item.url
                    )
                else:
                    state.state = "failed"
                    state.error = str(exc)[:200]
                    job.failed += 1
                    job.page_cache.pop(item.url, None)
                    self._push_result(job, item.url, "failed", service, None, 0, 0, 0, str(exc)[:300])
                    _loggers["orchestrator"].error("[%s] ✗ %s: %s", job.job_id, item.url, str(exc)[:240])
                    return UrlOutcome("failed", item)
            else:
                if provider_result.delegated:
                    state.state = "delegated"
                    job.delegated += 1
                    usage["urls"] += 1
                    job.page_cache.pop(item.url, None)
                    self._push_result(job, item.url, "delegated", service, service.service_type, 0, 0, 0,
                                      "Delegado: el flujo enviará los contactos al webhook")
                    _loggers["fallback"].info(
                        "[%s] %s delegada a %s: los contactos llegarán por el webhook", job.job_id, item.url, service.name
                    )
                    return UrlOutcome("delegated", item)
                normalized, _invalid = normalize_contact_dicts(provider_result.contacts, page.final_url)
                contacts = self._verify(page, normalized)
                extractor = service.service_type
                discarded = len(normalized) - len(contacts)
                if discarded > 0:
                    _loggers["orchestrator"].warning(
                        "[%s] %s devolvió %d contacto(s) que no aparecen en %s: descartados",
                        job.job_id, service.name, discarded, item.url,
                    )

        # 3) Guardado con deduplicación (y filtro de la lista de exclusión). El texto de la página
        #    sirve de pista para clasificar los contactos por país y sector.
        hint = classify_page(page.final_url, page.title, page.text) if contacts else None
        try:
            result = await asyncio.to_thread(
                save_contacts, contacts, service_origin=INTERNAL_ORIGIN, batch_id=batch_id,
                default_source_url=page.final_url, extracted_by=extractor, hint=hint,
            )
        except SuppressionUnavailable:
            return self._fail_compliance(job, item, state, service)
        state.state = "done"
        state.found = len(contacts)
        state.saved = result.saved
        state.duplicates = result.ignored_duplicates
        state.suppressed = result.suppressed
        job.processed += 1
        job.contacts_found += len(contacts)
        job.saved += result.saved
        job.ignored_duplicates += result.ignored_duplicates
        job.suppressed += result.suppressed
        for reason, count in result.suppressed_by_reason.items():
            job.suppressed_by_reason[reason] = job.suppressed_by_reason.get(reason, 0) + count
        usage["urls"] += 1
        usage["contacts_saved"] += result.saved
        job.page_cache.pop(item.url, None)
        self._push_result(job, item.url, "done", service, extractor, len(contacts), result.saved,
                          result.ignored_duplicates, None, result.suppressed)
        _loggers["orchestrator"].info(
            "[%s] ✓ %s → %d encontrados, %d nuevos, %d duplicados%s (%s)",
            job.job_id, item.url, len(contacts), result.saved, result.ignored_duplicates,
            f", {result.suppressed} bloqueados por la lista de exclusión" if result.suppressed else "", extractor,
        )
        if result.suppressed:
            _loggers["crm"].warning(
                "[%s] %s: %d contacto(s) no guardados por la lista de exclusión (%s)",
                job.job_id, item.url, result.suppressed,
                ", ".join(f"{c} {r}" for r, c in sorted(result.suppressed_by_reason.items())),
            )
        return UrlOutcome("done", item)


orchestrator = ScraperOrchestrator()
