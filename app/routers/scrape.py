from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status

from app.core.orchestrator import JobAlreadyRunningError, orchestrator
from app.schemas.scrape import PendingUrls, ScrapeStartRequest, ScrapeStartResponse, ScrapeStatus
from app.security import require_admin

router = APIRouter(prefix="/api/scrape", tags=["scrape"], dependencies=[Depends(require_admin)])


@router.post(
    "/start",
    response_model=ScrapeStartResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Inicia el scraping en segundo plano (rotación de 10 en 10)",
)
async def start_scrape(body: ScrapeStartRequest) -> ScrapeStartResponse:
    try:
        accepted, discarded = await orchestrator.start(
            body.urls,
            batch_size=body.batch_size,
            use_ai=body.use_ai,
            fallback_to_regex=body.fallback_to_regex,
            respect_robots_txt=body.respect_robots_txt,
            rotation_mode=body.rotation_mode,
            service_ids=body.service_ids,
        )
    except JobAlreadyRunningError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, detail=str(exc)) from exc
    return ScrapeStartResponse(
        accepted=accepted, discarded=discarded, status=ScrapeStatus.model_validate(orchestrator.status())
    )


@router.get("/status", response_model=ScrapeStatus, summary="Estado en tiempo real del motor interno")
async def scrape_status() -> ScrapeStatus:
    return ScrapeStatus.model_validate(orchestrator.status())


@router.post("/stop", response_model=ScrapeStatus, summary="Detiene el trabajo al terminar el lote en curso")
async def stop_scrape() -> ScrapeStatus:
    stopped = await orchestrator.stop()
    if not stopped:
        raise HTTPException(status.HTTP_409_CONFLICT, detail="No hay ningún trabajo en ejecución")
    return ScrapeStatus.model_validate(orchestrator.status())


@router.get("/pending", response_model=PendingUrls, summary="URLs que siguen en la cola (para reanudar)")
async def scrape_pending() -> PendingUrls:
    return PendingUrls.model_validate(orchestrator.pending_urls())
