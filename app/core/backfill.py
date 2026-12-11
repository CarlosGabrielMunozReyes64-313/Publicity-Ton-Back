"""Clasifica por país y sector los contactos guardados antes de que existiera la clasificación.

- Al arrancar el servidor (CLASSIFY_BACKFILL_ON_STARTUP=true) se lanza un hilo que recorre por
  páginas los contactos con `class_source IS NULL` y los completa. No bloquea el arranque ni la
  ingesta: los contactos nuevos ya llegan clasificados.
- `python -m app.cli classify-contacts` hace lo mismo a mano; con `--all` vuelve a clasificar
  todos (útil si se mejoran las listas de palabras de `app/core/classify.py`).
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable

from sqlalchemy import func, select, update

from app.core.classify import classify_contact
from app.core.logbus import get_logger
from app.database import SessionLocal
from app.models import Contact

log = get_logger("contacts")

PAGE_SIZE = 1000

_state_lock = threading.Lock()
_state: dict[str, object] = {"running": False, "done": 0, "total": 0}
_stop = threading.Event()


def pending_count() -> int:
    with SessionLocal() as db:
        return int(db.scalar(select(func.count(Contact.id)).where(Contact.class_source.is_(None))) or 0)


def classify_existing(
    *,
    reclassify_all: bool = False,
    page_size: int = PAGE_SIZE,
    progress: Callable[[int, int], None] | None = None,
    stop: threading.Event | None = None,
) -> int:
    """Clasifica por páginas. Devuelve cuántos contactos se clasificaron."""
    with SessionLocal() as db:
        base = select(func.count(Contact.id))
        if not reclassify_all:
            base = base.where(Contact.class_source.is_(None))
        total = int(db.scalar(base) or 0)
    done = 0
    last_id = 0
    while not (stop and stop.is_set()):
        with SessionLocal() as db:
            stmt = select(Contact.id, Contact.email, Contact.phone, Contact.source_url, Contact.batch_id).where(
                Contact.id > last_id
            )
            if not reclassify_all:
                stmt = stmt.where(Contact.class_source.is_(None))
            rows = db.execute(stmt.order_by(Contact.id).limit(page_size)).all()
            if not rows:
                break
            values = []
            for row in rows:
                result = classify_contact(
                    email=row.email, phone=row.phone, source_url=row.source_url, batch_id=row.batch_id
                )
                values.append(
                    {
                        "id": row.id,
                        "country": result.country,
                        "sector": result.sector,
                        "prospect_level": result.level,
                        "class_source": result.source,
                    }
                )
            db.execute(update(Contact), values)
            db.commit()
            last_id = rows[-1].id
            done += len(rows)
        if progress:
            progress(done, total)
    return done


def status() -> dict[str, object]:
    with _state_lock:
        return dict(_state)


def start_background_backfill() -> bool:
    """Lanza el hilo si hay contactos sin clasificar. Devuelve True si arrancó."""
    with _state_lock:
        if _state["running"]:
            return False
    try:
        total = pending_count()
    except Exception:  # pragma: no cover - base no disponible al arrancar
        log.exception("No se pudo contar los contactos sin clasificar")
        return False
    if not total:
        return False

    def run() -> None:
        started = time.monotonic()
        last_report = [0.0]

        def progress(done: int, all_rows: int) -> None:
            with _state_lock:
                _state["done"] = done
            now = time.monotonic()
            if now - last_report[0] >= 30 or done >= all_rows:
                last_report[0] = now
                log.info("Clasificando contactos antiguos por país y sector: %d de %d", done, all_rows)

        try:
            done = classify_existing(progress=progress, stop=_stop)
            log.info(
                "Clasificación de contactos antiguos terminada: %d contactos en %.0f s",
                done, time.monotonic() - started,
            )
        except Exception:  # pragma: no cover - defensivo
            log.exception("La clasificación de contactos antiguos se detuvo por un error")
        finally:
            with _state_lock:
                _state["running"] = False

    with _state_lock:
        _state.update(running=True, done=0, total=total)
    _stop.clear()
    log.info("Hay %d contactos sin clasificar: se clasifican en segundo plano", total)
    threading.Thread(target=run, name="classify-backfill", daemon=True).start()
    return True


def stop_background_backfill() -> None:
    _stop.set()
