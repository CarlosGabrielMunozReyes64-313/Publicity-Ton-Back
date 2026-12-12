"""Bus de logs en memoria para la terminal en tiempo real.

- Captura los logs del servidor (uvicorn), del orquestador, de la rotación de lotes, de los
  fallbacks, de los servicios y del webhook mediante un `logging.Handler`.
- Guarda las últimas N entradas en un buffer circular (consulta por polling: GET /api/logs).
- Reparte cada entrada a los suscriptores de Server-Sent Events (GET /api/logs/stream).
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import sys
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any

from app.config import settings

ROOT_LOGGER = "publicity_ton"

# Categorías de backend que la terminal permite filtrar
CATEGORIES: tuple[str, ...] = (
    "server",
    "http",
    "orchestrator",
    "rotation",
    "fallback",
    "webhook",
    "services",
    "contacts",
    "database",
    "auth",
    "users",
    "optout",
    "crm",  # módulo CRM: bajas, bloqueos de la ingesta y del scraper, elegibilidad
    "audit",  # bitácora de auditoría (cada evento guardado en audit_events)
    "mail",  # rutas de envío: correos enviados, clics, rebotes y fallos de los buzones
)

LEVELS: tuple[str, ...] = ("DEBUG", "INFO", "WARN", "ERROR")

_CLOSE = object()  # centinela para cerrar los streams al apagar el servidor


def level_name(levelno: int) -> str:
    if levelno >= logging.ERROR:
        return "ERROR"
    if levelno >= logging.WARNING:
        return "WARN"
    if levelno >= logging.INFO:
        return "INFO"
    return "DEBUG"


def category_for(logger_name: str) -> str:
    if logger_name.startswith(ROOT_LOGGER + "."):
        tail = logger_name[len(ROOT_LOGGER) + 1 :].split(".", 1)[0]
        return tail if tail in CATEGORIES else "server"
    if logger_name == "uvicorn.access":
        return "http"
    return "server"


def get_logger(category: str) -> logging.Logger:
    """Logger de una categoría: publicity_ton.<categoría>."""
    return logging.getLogger(f"{ROOT_LOGGER}.{category}")


class LogBus:
    def __init__(self, capacity: int = 2000) -> None:
        self.capacity = capacity
        self._buffer: deque[dict[str, Any]] = deque(maxlen=capacity)
        self._lock = threading.Lock()
        # Los ids parten de la hora actual en ms: siguen creciendo tras reiniciar el servidor,
        # así los clientes conectados con `since_id` no pierden las entradas nuevas.
        self._ids = itertools.count(int(time.time() * 1000))
        self._last_id = 0
        self._subscribers: set[asyncio.Queue] = set()
        self._loop: asyncio.AbstractEventLoop | None = None

    # ------------------------------------------------------------ bucle
    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def _dispatch(self, item: Any) -> None:
        loop = self._loop
        if loop is None or loop.is_closed() or not self._subscribers:
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            self._fanout(item)
        else:
            try:
                loop.call_soon_threadsafe(self._fanout, item)
            except RuntimeError:
                pass  # el bucle se está cerrando

    def _fanout(self, item: Any) -> None:
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(item)
            except asyncio.QueueFull:
                # Cliente lento: se descarta lo más antiguo de su cola para no bloquear el servidor
                try:
                    queue.get_nowait()
                    queue.put_nowait(item)
                except (asyncio.QueueEmpty, asyncio.QueueFull):
                    pass

    # ---------------------------------------------------------- escritura
    def publish(
        self,
        level: str,
        category: str,
        message: str,
        *,
        logger_name: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            entry_id = next(self._ids)
            self._last_id = entry_id
            entry = {
                "id": entry_id,
                "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                "source": "backend",
                "level": level if level in LEVELS else "INFO",
                "category": category if category in CATEGORIES else "server",
                "message": message[:4000],
                "logger": logger_name,
            }
            self._buffer.append(entry)
        self._dispatch(entry)
        return entry

    def clear(self) -> int:
        with self._lock:
            removed = len(self._buffer)
            self._buffer.clear()
        self._dispatch({"type": "clear", "ts": datetime.now(timezone.utc).isoformat()})
        return removed

    # ------------------------------------------------------------ lectura
    @property
    def last_id(self) -> int:
        return self._last_id

    def size(self) -> int:
        return len(self._buffer)

    def snapshot(
        self,
        *,
        since_id: int = 0,
        limit: int = 500,
        levels: set[str] | None = None,
        categories: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        with self._lock:
            items = [e for e in self._buffer if e["id"] > since_id]
        if levels:
            items = [e for e in items if e["level"] in levels]
        if categories:
            items = [e for e in items if e["category"] in categories]
        return items[-limit:] if limit else items

    # --------------------------------------------------------- suscriptores
    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=1000)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self._subscribers.discard(queue)

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def close_subscribers(self) -> None:
        """Cierra los streams SSE abiertos (para que el servidor pueda reiniciarse sin esperar)."""
        self._dispatch(_CLOSE)

    @staticmethod
    def is_close(item: Any) -> bool:
        return item is _CLOSE


logbus = LogBus(capacity=settings.log_buffer_size)


class LogBusHandler(logging.Handler):
    """Envía los registros de `logging` al bus en memoria."""

    def emit(self, record: logging.LogRecord) -> None:  # pragma: no cover - trivial
        try:
            category = getattr(record, "category", None) or category_for(record.name)
            message = record.getMessage()
            if record.exc_info:
                message = f"{message}\n{logging.Formatter().formatException(record.exc_info)}"
            logbus.publish(level_name(record.levelno), category, message, logger_name=record.name)
        except Exception:
            self.handleError(record)


class StdSplitHandler(logging.StreamHandler):
    """INFO/DEBUG a stdout y WARNING/ERROR a stderr.

    Railway (y otros PaaS) marcan como error todo lo que llega por stderr: así los logs normales
    aparecen como info y solo las advertencias y errores se destacan.
    """

    def emit(self, record: logging.LogRecord) -> None:  # pragma: no cover - trivial
        self.stream = sys.stderr if record.levelno >= logging.WARNING else sys.stdout
        super().emit(record)


class _CategoryFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        record.category_label = getattr(record, "category", None) or category_for(record.name)
        return super().format(record)


_installed = False


def install_log_capture() -> None:
    """Conecta el bus a los loggers del proyecto y de uvicorn (idempotente)."""
    global _installed
    if _installed:
        return
    _installed = True

    handler = LogBusHandler(level=logging.DEBUG)

    project = logging.getLogger(ROOT_LOGGER)
    project.setLevel(getattr(logging, settings.log_level, logging.INFO))
    project.addHandler(handler)
    console = StdSplitHandler()
    console.setFormatter(_CategoryFormatter("%(levelname)-7s [%(category_label)s] %(message)s"))
    project.addHandler(console)
    project.propagate = False

    for name in ("uvicorn.error", "fastapi"):
        logging.getLogger(name).addHandler(handler)

    # Los manejadores de consola de uvicorn escriben todo en stderr: se reparten igual que los del proyecto
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        target = logging.getLogger(name)
        for index, existing in enumerate(list(target.handlers)):
            if type(existing) is logging.StreamHandler and existing.stream in (sys.stderr, sys.stdout):
                replacement = StdSplitHandler()
                replacement.setFormatter(existing.formatter)
                replacement.setLevel(existing.level)
                target.handlers[index] = replacement


def install_shutdown_signal_hook() -> None:
    """Al recibir SIGINT/SIGTERM, uvicorn espera a que terminen las conexiones abiertas.

    Los streams SSE nunca terminan solos, así que se encadena un manejador que los cierra antes
    de delegar en el de uvicorn (evita que `--reload` o Ctrl+C se queden esperando).
    Debe llamarse desde el hilo principal, con el servidor ya en marcha (lifespan).
    """
    import signal
    import threading as _threading

    if _threading.current_thread() is not _threading.main_thread():
        return
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            previous = signal.getsignal(sig)
        except (ValueError, OSError):  # pragma: no cover
            continue
        if getattr(previous, "_publicity_ton_hook", False):
            continue

        def handler(signum, frame, _previous=previous):  # type: ignore[no-untyped-def]
            logbus.close_subscribers()
            if callable(_previous):
                _previous(signum, frame)
            elif _previous == signal.SIG_DFL and signum == signal.SIGINT:
                raise KeyboardInterrupt

        handler._publicity_ton_hook = True  # type: ignore[attr-defined]
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError):  # pragma: no cover
            pass
