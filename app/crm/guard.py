"""Filtro de cumplimiento para la ingesta de contactos.

Lo usan:
- `app.core.storage.save_contacts` → webhook POST /api/webhook/ingest y motor de scraping;
- el orquestador del scraper → antes de descargar una URL cuyo dominio pertenece a una empresa
  que se dio de baja por NIT;
- POST /api/crm/compliance/check-contacts → para que n8n, Dify, Make… consulten antes de enviar.

Falla cerrada: si la lista de exclusión no responde se lanza `SuppressionUnavailable` y no se
guarda nada (el webhook responde 503 para que la herramienta externa reintente).
Se desactiva con OPTOUT_ENFORCE_ON_INGEST=false (no recomendado).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field

from sqlalchemy.exc import SQLAlchemyError

from app.config import settings
from app.core.normalizer import NormalizedContact
from app.crm.suppression import (
    SuppressionHit,
    SuppressionUnavailable,
    company_domains,
    domain_match,
    host_of,
    index_for,
)

__all__ = ["GuardResult", "SuppressionUnavailable", "enforcement_enabled", "filter_contacts", "url_blocked_domain"]


def enforcement_enabled() -> bool:
    return settings.optout_enforce_on_ingest


@dataclass
class GuardResult:
    allowed: list[NormalizedContact] = field(default_factory=list)
    blocked: list[tuple[NormalizedContact, SuppressionHit]] = field(default_factory=list)

    @property
    def by_reason(self) -> dict[str, int]:
        return dict(Counter(hit.reason for _, hit in self.blocked))


def filter_contacts(contacts: Iterable[NormalizedContact]) -> GuardResult:
    items = list(contacts)
    if not items or not enforcement_enabled():
        return GuardResult(allowed=items)
    index = index_for((c.email for c in items), (c.phone for c in items))
    result = GuardResult()
    for contact in items:
        hit = index.match(contact.email, contact.phone)
        if hit is None:
            result.allowed.append(contact)
        else:
            result.blocked.append((contact, hit))
    return result


def url_blocked_domain(url: str) -> str | None:
    """Dominio de empresa excluida que cubre la URL (None = se puede procesar)."""
    if not enforcement_enabled() or not settings.optout_block_company_domains:
        return None
    try:
        domains = company_domains()
    except SQLAlchemyError as exc:
        raise SuppressionUnavailable("La lista de exclusión no está disponible") from exc
    return domain_match(host_of(url), domains) if domains else None
