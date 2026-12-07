"""Constantes compartidas (orígenes y tipos de servicio)."""

from __future__ import annotations

from enum import Enum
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


# --------------------------------------------------------------------------- #
# Usuarios registrados, contactos empresariales y lista de exclusión
# (los valores coinciden con los CHECK de sql/postgres_schema.sql)
# --------------------------------------------------------------------------- #
class UserRole(str, Enum):
    """admin: gestiona usuarios y todo lo demás · operator: crea/edita · viewer: solo lectura."""

    ADMIN = "admin"
    OPERATOR = "operator"
    VIEWER = "viewer"


class MarketingStatus(str, Enum):
    ACTIVE = "active"  # se le puede escribir
    UNSUBSCRIBED = "unsubscribed"  # declinó (está en la lista de exclusión)
    BOUNCED = "bounced"  # el correo rebota


class OptoutSource(str, Enum):
    MANUAL = "manual"  # registrado a mano desde el panel
    IMPORT = "import"  # lista importada (CSV/JSON)
    FUTURE_EMAIL_UNSUBSCRIBE = "future_email_unsubscribe"  # enlace de baja de un correo publicitario
    WEBHOOK = "webhook"  # n8n, proveedor de correo u otro sistema externo


# --------------------------------------------------------------------------- #
# Módulo CRM integrado (valores del antiguo microservicio Publicity-Ton-CRM)
# --------------------------------------------------------------------------- #
class LeadSource(str, Enum):
    """Origen de un contacto empresarial (company_contacts.lead_source)."""

    MANUAL = "MANUAL"
    WEB_FORM = "WEB_FORM"
    CSV_IMPORT = "CSV_IMPORT"
    SCRAPING = "SCRAPING"
    API = "API"
    REFERRAL = "REFERRAL"
    EVENT = "EVENT"
    OTHER = "OTHER"


class DeclineReason(str, Enum):
    """Motivo codificado de una baja (optout.excluded_contacts.decline_reason)."""

    NO_INTERESA = "NO_INTERESA"
    CORREO_INCORRECTO = "CORREO_INCORRECTO"
    SPAM = "SPAM"
    OTRO = "OTRO"


# Motivo por el que la ingesta (webhook o scraper) bloqueó un contacto
SuppressionMatch = Literal["email", "phone", "company_domain"]
