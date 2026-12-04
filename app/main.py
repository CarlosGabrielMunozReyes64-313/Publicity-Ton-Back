"""Punto de entrada de Publicity-Ton-Back (FastAPI)."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import get_webhook_api_keys, settings, webhook_key_from_env
from app.core.orchestrator import orchestrator
from app.database import init_db
from app.routers import contacts, items, meta, scrape, services, stats, webhook

logger = logging.getLogger("publicity_ton")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    keys = get_webhook_api_keys()
    if not webhook_key_from_env():
        logger.warning("X-API-Key del webhook guardada en %s", settings.webhook_key_file)
    logger.info("Webhook listo en POST /api/webhook/ingest (%d clave(s) válidas)", len(keys))
    yield
    await orchestrator.shutdown()


app = FastAPI(
    title="Publicity-Ton",
    description=(
        "API del proyecto Publicity-Ton: recolección, limpieza y almacenamiento privado de contactos "
        "públicos (correos y teléfonos) en una base de datos común. Fuentes: motor interno de scraping "
        "con rotación de 10 en 10 por servicio y webhook para agentes externos (n8n, Dify, Make, Zapier, "
        "Coze, Botpress y Gemini)."
    ),
    version=settings.version,
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Rutas existentes (se mantienen)
app.include_router(items.router)

# Sistema de contactos
app.include_router(meta.router)
app.include_router(stats.router)
app.include_router(contacts.router)
app.include_router(scrape.router)
app.include_router(webhook.router)
app.include_router(services.router)


@app.get("/")
def inicio():
    return {
        "mensaje": "¡Bienvenido a Publicity-Ton!",
        "docs": "/docs",
        "webhook": "POST /api/webhook/ingest (cabecera X-API-Key)",
    }
