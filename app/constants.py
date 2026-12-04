"""Constantes compartidas (orígenes y tipos de servicio)."""

from __future__ import annotations

from typing import Literal, get_args

# Orígenes válidos para la columna `contacts.service_origin`
ServiceOrigin = Literal[
    "n8n",
    "dify",
    "make",
    "zapier",
    "coze",
    "botpress",
    "gemini",
    "custom_agent",
    "internal_scraper",
]
SERVICE_ORIGINS: tuple[str, ...] = get_args(ServiceOrigin)

# Orígenes que pueden enviar datos por el webhook (todos menos el motor interno)
WEBHOOK_ORIGINS: tuple[str, ...] = tuple(o for o in SERVICE_ORIGINS if o != "internal_scraper")

# Tipos válidos para la columna `agent_services.service_type`
ServiceType = Literal[
    "n8n",
    "dify",
    "make",
    "zapier",
    "coze",
    "botpress",
    "gemini",
    "openai_compatible",
]
SERVICE_TYPES: tuple[str, ...] = get_args(ServiceType)

# Extractor usado por el motor interno cuando no hay servicio de IA (solo regex)
REGEX_EXTRACTOR = "regex"
EXTRACTORS: tuple[str, ...] = SERVICE_TYPES + (REGEX_EXTRACTOR,)

INTERNAL_ORIGIN = "internal_scraper"

# Alias tolerantes para el webhook (plataformas no-code suelen enviar variantes)
ORIGIN_ALIASES: dict[str, str] = {
    "n8n.io": "n8n",
    "dify.ai": "dify",
    "make.com": "make",
    "integromat": "make",
    "zapier.com": "zapier",
    "coze.com": "coze",
    "botpress.com": "botpress",
    "google_gemini": "gemini",
    "gemini_agent": "gemini",
    "gem": "gemini",
    "gems": "gemini",
    "google_ai_studio": "gemini",
    "vertex": "gemini",
    "vertex_ai": "gemini",
    "custom": "custom_agent",
    "agent": "custom_agent",
    "openai_compatible": "custom_agent",
}
