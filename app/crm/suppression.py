"""Índice de la lista de exclusión para la ingesta, el scraper y la elegibilidad publicitaria.

Un contacto queda bloqueado si:
1. `email`          su correo está en optout.excluded_contacts;
2. `phone`          su teléfono coincide (últimos 10 dígitos) con el teléfono de una baja;
3. `company_domain` su correo pertenece al dominio corporativo de una empresa que se dio de baja
                    por NIT ("la baja aplica a toda la empresa", regla del CRM).

Los dominios de empresa se obtienen de las bajas con NIT: el dominio del correo de la baja y,
de company_contacts con ese NIT, el dominio del correo corporativo y del sitio web. Nunca se
bloquean dominios de correo gratuito (gmail.com, hotmail.com…) ni de redes sociales.
El cálculo se guarda en caché `OPTOUT_DOMAIN_CACHE_SECONDS` y se invalida en cada baja.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from urllib.parse import urlparse

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import settings
from app.core.logbus import get_logger
from app.core.normalizer import normalize_email, normalize_phone

log = get_logger("crm")

_CHUNK = 500

FREE_EMAIL_DOMAINS: frozenset[str] = frozenset(
    {
        "gmail.com", "googlemail.com", "hotmail.com", "hotmail.es", "hotmail.co", "outlook.com", "outlook.es",
        "live.com", "live.com.mx", "msn.com", "yahoo.com", "yahoo.es", "yahoo.com.co", "yahoo.com.mx", "ymail.com",
        "icloud.com", "me.com", "mac.com", "aol.com", "protonmail.com", "proton.me", "pm.me", "gmx.com", "gmx.es",
        "mail.com", "zoho.com", "zohomail.com", "yandex.com", "tutanota.com", "fastmail.com", "hey.com",
        "une.net.co", "etb.net.co", "emcali.net.co", "telmex.net.co", "epm.net.co", "uniweb.net.co",
    }
)
# Hosts compartidos por muchas empresas: un sitio web en ellos nunca bloquea el dominio completo
SHARED_HOSTS: frozenset[str] = frozenset(
    {
        "facebook.com", "m.facebook.com", "fb.com", "instagram.com", "linkedin.com", "twitter.com", "x.com",
        "tiktok.com", "youtube.com", "wa.me", "whatsapp.com", "api.whatsapp.com", "linktr.ee", "google.com",
        "sites.google.com", "goo.gl", "maps.google.com", "business.site", "wixsite.com", "wix.com",
        "blogspot.com", "wordpress.com", "github.io", "vercel.app", "netlify.app", "carrd.co", "bit.ly",
        "mercadolibre.com.co", "mercadolibre.com", "paginasamarillas.com.co",
    }
)
# Plataformas donde cada subdominio es un cliente distinto (empresa.wixsite.com sí se puede bloquear)
TENANT_PLATFORMS: frozenset[str] = frozenset(
    {"wixsite.com", "blogspot.com", "wordpress.com", "github.io", "vercel.app", "netlify.app", "business.site"}
)

_DIGITS = re.compile(r"\D")


class SuppressionUnavailable(RuntimeError):
    """No se pudo consultar la lista de exclusión: la ingesta se detiene (falla cerrada)."""


# --------------------------------------------------------------------------- #
# Normalización
# --------------------------------------------------------------------------- #
def phone_key(phone: object) -> str | None:
    """Últimos 10 dígitos (igual que public.pt_phone_key). Menos de 7 dígitos → None."""
    if phone is None:
        return None
    digits = _DIGITS.sub("", str(phone))
    return digits[-10:] if len(digits) >= 7 else None


def email_domain(email: str | None) -> str | None:
    if not email or "@" not in email:
        return None
    return email.rsplit("@", 1)[1].strip().lower() or None


def _free_domains() -> frozenset[str]:
    extra = settings.optout_extra_free_email_domains
    return FREE_EMAIL_DOMAINS | frozenset(extra) if extra else FREE_EMAIL_DOMAINS


def is_blockable_domain(domain: str | None) -> bool:
    """Dominio corporativo que se puede bloquear (no gratuito, no compartido, con punto).

    `empresa.wixsite.com` sí (cada subdominio es un cliente distinto); `es-la.facebook.com` no.
    """
    if not domain or "." not in domain:
        return False
    domain = domain.lower().strip(".")
    if domain in _free_domains() or domain in SHARED_HOSTS:
        return False
    for shared in SHARED_HOSTS:
        if domain.endswith("." + shared):
            return shared in TENANT_PLATFORMS
    return True


def host_of(url: str | None) -> str | None:
    if not url:
        return None
    candidate = url if re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://", url) else f"https://{url}"
    try:
        host = urlparse(candidate).hostname
    except ValueError:
        return None
    if not host:
        return None
    host = host.lower().strip(".")
    return host[4:] if host.startswith("www.") else host


def domain_match(host: str | None, domains: Iterable[str]) -> str | None:
    """Devuelve el dominio bloqueado que cubre `host` (igual o subdominio)."""
    if not host:
        return None
    host = host.lower()
    for domain in domains:
        if host == domain or host.endswith("." + domain):
            return domain
    return None


def _chunks(values: Sequence[str], size: int = _CHUNK) -> Iterable[Sequence[str]]:
    for start in range(0, len(values), size):
        yield values[start : start + size]


# --------------------------------------------------------------------------- #
# Índice
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class SuppressionHit:
    reason: str  # "email" | "phone" | "company_domain"
    value: str


@dataclass
class SuppressionIndex:
    emails: set[str] = field(default_factory=set)
    phone_keys: set[str] = field(default_factory=set)
    domains: frozenset[str] = frozenset()

    def match(self, email: str | None, phone: str | None) -> SuppressionHit | None:
        if email and email in self.emails:
            return SuppressionHit("email", email)
        key = phone_key(phone)
        if key and key in self.phone_keys:
            return SuppressionHit("phone", phone or key)
        if email and self.domains:
            domain = domain_match(email_domain(email), self.domains)
            if domain:
                return SuppressionHit("company_domain", domain)
        return None

    def url_blocked(self, url: str) -> str | None:
        return domain_match(host_of(url), self.domains) if self.domains else None

    @property
    def empty(self) -> bool:
        return not (self.emails or self.phone_keys or self.domains)


# --------------------------------------------------------------------------- #
# Dominios de empresa (bajas con NIT), con caché
# --------------------------------------------------------------------------- #
_cache_lock = threading.Lock()
_cache: dict[str, object] = {"expires": 0.0, "domains": frozenset(), "version": 0}
_version = 0


def invalidate_cache() -> None:
    """Llamar después de registrar, importar o retirar bajas."""
    global _version
    with _cache_lock:
        _version += 1
        _cache["expires"] = 0.0


def compute_company_domains(odb: Session, db: Session) -> frozenset[str]:
    from app.models import CompanyContact
    from app.models_optout import ExcludedContact

    rows = odb.execute(
        select(ExcludedContact.email, ExcludedContact.nit).where(ExcludedContact.nit.is_not(None))
    ).all()
    domains: set[str] = set()
    nits: set[str] = set()
    for email, nit in rows:
        nits.add(nit)
        domain = email_domain(email)
        if is_blockable_domain(domain):
            domains.add(domain)  # type: ignore[arg-type]
    nit_list = sorted(nits)
    for chunk in _chunks(nit_list):
        for corporate_email, website in db.execute(
            select(CompanyContact.corporate_email, CompanyContact.website).where(CompanyContact.nit.in_(chunk))
        ).all():
            for domain in (email_domain(corporate_email), host_of(website)):
                if is_blockable_domain(domain):
                    domains.add(domain)  # type: ignore[arg-type]
    return frozenset(domains)


def company_domains(odb: Session | None = None, db: Session | None = None, *, force: bool = False) -> frozenset[str]:
    if not settings.optout_block_company_domains:
        return frozenset()
    now = time.monotonic()
    with _cache_lock:
        if not force and now < float(_cache["expires"]) and _cache["version"] == _version:  # type: ignore[arg-type]
            return _cache["domains"]  # type: ignore[return-value]
        version = _version
    from app.database import SessionLocal, optout_session

    if odb is not None and db is not None:
        domains = compute_company_domains(odb, db)
    else:
        with optout_session() as own_odb, SessionLocal() as own_db:
            domains = compute_company_domains(own_odb, own_db)
    with _cache_lock:
        if version == _version:
            _cache.update(expires=now + settings.optout_domain_cache_seconds, domains=domains, version=version)
    return domains


# --------------------------------------------------------------------------- #
# Construcción del índice
# --------------------------------------------------------------------------- #
def index_for(emails: Iterable[str | None], phones: Iterable[str | None]) -> SuppressionIndex:
    """Índice mínimo para un lote (consultas IN por trozos). Lanza SuppressionUnavailable si falla."""
    from app.database import optout_session
    from app.models_optout import ExcludedContact

    email_list = sorted({e for e in emails if e})
    key_list = sorted({k for k in (phone_key(p) for p in phones) if k})
    index = SuppressionIndex()
    try:
        with optout_session() as odb:
            for chunk in _chunks(email_list):
                index.emails.update(odb.scalars(select(ExcludedContact.email).where(ExcludedContact.email.in_(chunk))))
            for chunk in _chunks(key_list):
                index.phone_keys.update(
                    odb.scalars(select(ExcludedContact.phone_key).where(ExcludedContact.phone_key.in_(chunk)))
                )
        index.domains = company_domains()
    except SQLAlchemyError as exc:
        log.error("Lista de exclusión no disponible: la ingesta se detiene (%s)", str(exc).splitlines()[0][:200])
        raise SuppressionUnavailable("La lista de exclusión no está disponible") from exc
    return index


def full_index(odb: Session, db: Session) -> SuppressionIndex:
    """Índice completo (para re-sincronizar los contactos ya guardados)."""
    from app.models_optout import ExcludedContact

    index = SuppressionIndex()
    for email, key in odb.execute(select(ExcludedContact.email, ExcludedContact.phone_key)).all():
        index.emails.add(email)
        if key:
            index.phone_keys.add(key)
    index.domains = company_domains(odb, db, force=True)
    return index


def index_from_rows(rows: Iterable[tuple[str | None, str | None, str | None]], db: Session) -> SuppressionIndex:
    """Índice a partir de bajas recién registradas: (email, phone, nit)."""
    from app.models import CompanyContact

    index = SuppressionIndex()
    nits: set[str] = set()
    domains: set[str] = set()
    for email, phone, nit in rows:
        if email:
            index.emails.add(email)
        key = phone_key(phone)
        if key:
            index.phone_keys.add(key)
        if nit and settings.optout_block_company_domains:
            nits.add(nit)
            if is_blockable_domain(email_domain(email)):
                domains.add(email_domain(email))  # type: ignore[arg-type]
    for chunk in _chunks(sorted(nits)):
        for corporate_email, website in db.execute(
            select(CompanyContact.corporate_email, CompanyContact.website).where(CompanyContact.nit.in_(chunk))
        ).all():
            for domain in (email_domain(corporate_email), host_of(website)):
                if is_blockable_domain(domain):
                    domains.add(domain)  # type: ignore[arg-type]
    index.domains = frozenset(domains)
    return index


def normalize_optout_phone(value: object) -> str | None:
    """Teléfono de una baja: mismo formato que `contacts.phone`. Lanza ValueError si no es válido."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    normalized = normalize_phone(value)
    if normalized is None:
        raise ValueError("Teléfono inválido: usa entre 7 y 15 dígitos (ej. +57 300 123 4567)")
    return normalized


def normalize_optout_email(value: object) -> str | None:
    return normalize_email(value)
