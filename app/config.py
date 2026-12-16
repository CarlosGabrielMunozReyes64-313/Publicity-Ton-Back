"""Configuración central de Publicity-Ton-Back.

Todos los valores se leen de variables de entorno (o de un archivo `.env` en la
raíz del proyecto). Ver `.env.example` para la lista completa.
"""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "y", "si", "sí", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    try:
        return int(raw) if raw not in (None, "") else default
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    try:
        return float(raw) if raw not in (None, "") else default
    except ValueError:
        return default


def _env_list(name: str, default: list[str]) -> list[str]:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return [item.strip() for item in raw.split(",") if item.strip()]


def normalize_database_url(url: str) -> str:
    """Adapta la URL de la base de datos al driver que usa SQLAlchemy.

    Railway entrega `postgresql://...` (o `postgres://...` en plantillas antiguas). SQLAlchemy
    necesita saber el driver: con psycopg 3 el esquema correcto es `postgresql+psycopg://`.
    Las URLs SQLite y las que ya indican driver se dejan igual.
    """
    url = (url or "").strip()
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://") :]
    return url


def safe_database_url(url: str) -> str:
    """URL apta para logs: nunca muestra la contraseña."""
    try:
        from sqlalchemy.engine import make_url

        return make_url(url).render_as_string(hide_password=True)
    except Exception:  # pragma: no cover - URL malformada
        return url.split("@")[-1]


DEFAULT_CORS_ORIGIN_REGEX = (
    r"^https?://("
    r"localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\]"
    r"|10(?:\.\d{1,3}){3}"
    r"|192\.168(?:\.\d{1,3}){2}"
    r"|172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2}"
    r"|[a-z0-9-]+\.local"
    r")(?::\d{1,5})?$"
)


@dataclass(frozen=True)
class Settings:
    app_name: str = "Publicity-Ton"
    version: str = "1.0.0"

    # Base de datos común (bloque 1: scraper, usuarios y contactos empresariales).
    # Local: SQLite. Railway: ${{Postgres.DATABASE_URL}} (red privada, sin coste de salida).
    database_url: str = field(
        default_factory=lambda: normalize_database_url(
            os.getenv("DATABASE_URL", "").strip()
            or f"sqlite:///{(BASE_DIR / 'contacts_storage.db').as_posix()}"
        )
    )
    # Bloque 2: lista de exclusión publicitaria, con su propia conexión. Vacío = misma base
    # que DATABASE_URL (recomendado: esquema `optout` aislado y triggers entre bloques).
    optout_database_url: str = field(
        default_factory=lambda: normalize_database_url(os.getenv("OPTOUT_DATABASE_URL", "").strip())
    )
    # Aplica sql/postgres_schema.sql al arrancar (idempotente). Desactívalo si prefieres
    # ejecutarlo solo como Pre-Deploy Command en Railway (`python -m app.cli db-init`).
    db_auto_migrate: bool = field(default_factory=lambda: _env_bool("DB_AUTO_MIGRATE", True))
    db_pool_size: int = field(default_factory=lambda: max(1, _env_int("DB_POOL_SIZE", 5)))
    db_max_overflow: int = field(default_factory=lambda: max(0, _env_int("DB_MAX_OVERFLOW", 5)))
    optout_db_pool_size: int = field(default_factory=lambda: max(1, _env_int("OPTOUT_DB_POOL_SIZE", 2)))
    # true si DATABASE_URL apunta a PgBouncer en modo transacción (desactiva sentencias preparadas)
    db_pgbouncer: bool = field(default_factory=lambda: _env_bool("DB_PGBOUNCER", False))

    # Usuarios registrados (login con token Bearer)
    auth_jwt_secret_env: str = field(default_factory=lambda: os.getenv("AUTH_JWT_SECRET", "").strip())
    auth_secret_file: Path = field(
        default_factory=lambda: Path(os.getenv("AUTH_SECRET_FILE", str(BASE_DIR / ".auth_jwt_secret")))
    )
    auth_token_ttl_minutes: int = field(
        default_factory=lambda: min(max(_env_int("AUTH_TOKEN_TTL_MINUTES", 480), 5), 60 * 24 * 30)
    )
    # Permite que cualquiera solicite una cuenta (queda pendiente hasta que un admin la apruebe).
    # ALLOW_ACCESS_REQUESTS es el nombre que usaba el CRM: se acepta como alias.
    allow_self_registration: bool = field(
        default_factory=lambda: _env_bool("ALLOW_SELF_REGISTRATION", _env_bool("ALLOW_ACCESS_REQUESTS", True))
    )
    password_min_length: int = field(default_factory=lambda: max(8, _env_int("PASSWORD_MIN_LENGTH", 10)))
    login_max_attempts: int = field(default_factory=lambda: max(3, _env_int("LOGIN_MAX_ATTEMPTS", 5)))
    login_window_minutes: int = field(default_factory=lambda: max(1, _env_int("LOGIN_WINDOW_MINUTES", 15)))

    # Lista de exclusión: enlace público de baja para los futuros correos publicitarios.
    # PUBLIC_UNSUBSCRIBE_ENABLED / UNSUBSCRIBE_TOKEN_SECRET son los nombres del CRM (alias).
    optout_public_unsubscribe_enabled: bool = field(
        default_factory=lambda: _env_bool(
            "OPTOUT_PUBLIC_UNSUBSCRIBE_ENABLED", _env_bool("PUBLIC_UNSUBSCRIBE_ENABLED", False)
        )
    )
    optout_token_secret_env: str = field(
        default_factory=lambda: (
            os.getenv("OPTOUT_TOKEN_SECRET", "").strip() or os.getenv("UNSUBSCRIBE_TOKEN_SECRET", "").strip()
        )
    )
    # Validez de los enlaces de baja (días). 0 = sin caducidad.
    unsubscribe_token_ttl_days: int = field(default_factory=lambda: max(0, _env_int("UNSUBSCRIBE_TOKEN_TTL_DAYS", 365)))
    max_optout_import_rows: int = field(default_factory=lambda: max(1, _env_int("MAX_OPTOUT_IMPORT_ROWS", 20000)))

    # ---- Módulo CRM integrado ----
    # Webhook de bajas firmado con HMAC (cabecera X-Signature: t=<unix>,v1=<hex>). Vacío = desactivado.
    suppression_webhook_secret: str = field(default_factory=lambda: os.getenv("SUPPRESSION_WEBHOOK_SECRET", "").strip())
    suppression_webhook_tolerance_seconds: int = field(
        default_factory=lambda: max(30, _env_int("SUPPRESSION_WEBHOOK_TOLERANCE_SECONDS", 300))
    )
    # La ingesta (webhook /api/webhook/ingest y motor de scraping) consulta la lista de exclusión
    optout_enforce_on_ingest: bool = field(default_factory=lambda: _env_bool("OPTOUT_ENFORCE_ON_INGEST", True))
    # Una baja con NIT bloquea el dominio corporativo de esa empresa (correos y páginas a raspar)
    optout_block_company_domains: bool = field(
        default_factory=lambda: _env_bool("OPTOUT_BLOCK_COMPANY_DOMAINS", True)
    )
    # Dominios de correo gratuito adicionales que nunca se bloquean como "dominio de empresa"
    optout_extra_free_email_domains: list[str] = field(
        default_factory=lambda: [d.lower() for d in _env_list("OPTOUT_EXTRA_FREE_EMAIL_DOMAINS", [])]
    )
    # Segundos que se reutiliza el cálculo de dominios bloqueados (se invalida en cada baja)
    optout_domain_cache_seconds: int = field(default_factory=lambda: max(0, _env_int("OPTOUT_DOMAIN_CACHE_SECONDS", 60)))
    # Días que se conservan los eventos de auditoría al ejecutar `python -m app.cli audit-prune`
    audit_retention_days: int = field(default_factory=lambda: max(30, _env_int("AUDIT_RETENTION_DAYS", 1825)))

    @property
    def resolved_optout_database_url(self) -> str:
        return self.optout_database_url or self.database_url

    # Seguridad
    webhook_api_keys_env: list[str] = field(default_factory=lambda: _env_list("WEBHOOK_API_KEY", []))
    webhook_key_file: Path = field(
        default_factory=lambda: Path(os.getenv("WEBHOOK_KEY_FILE", str(BASE_DIR / ".webhook_api_key")))
    )
    admin_api_key: str = field(default_factory=lambda: os.getenv("ADMIN_API_KEY", "").strip())
    public_base_url: str = field(default_factory=lambda: os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/"))
    cors_origins: list[str] = field(
        default_factory=lambda: _env_list(
            "CORS_ORIGINS",
            ["http://localhost:5173", "http://127.0.0.1:5173", "http://localhost:4173", "http://127.0.0.1:4173"],
        )
    )
    # Orígenes locales/dinámicos de desarrollo (cualquier puerto): localhost, 127.0.0.1, [::1],
    # redes privadas 10.x / 172.16-31.x / 192.168.x y nombres *.local. Vacío = desactivado.
    cors_origin_regex: str | None = field(
        default_factory=lambda: (
            os.getenv("CORS_ORIGIN_REGEX", DEFAULT_CORS_ORIGIN_REGEX).strip() or None
        )
    )
    # Permite cualquier origen (útil si el frontend se publica en otro dominio o túnel)
    cors_allow_all: bool = field(default_factory=lambda: _env_bool("CORS_ALLOW_ALL", False))

    # Motor de scraping
    default_batch_size: int = field(default_factory=lambda: _env_int("DEFAULT_BATCH_SIZE", 10))
    max_batch_size: int = field(default_factory=lambda: _env_int("MAX_BATCH_SIZE", 50))
    max_urls_per_job: int = field(default_factory=lambda: _env_int("MAX_URLS_PER_JOB", 5000))
    fetch_timeout_seconds: float = field(default_factory=lambda: _env_float("FETCH_TIMEOUT_SECONDS", 15.0))
    ai_timeout_seconds: float = field(default_factory=lambda: _env_float("AI_TIMEOUT_SECONDS", 90.0))
    max_html_bytes: int = field(default_factory=lambda: _env_int("MAX_HTML_BYTES", 3_000_000))
    max_content_chars: int = field(default_factory=lambda: _env_int("MAX_CONTENT_CHARS", 12_000))
    max_service_failures: int = field(default_factory=lambda: _env_int("MAX_SERVICE_FAILURES", 3))
    max_url_attempts: int = field(default_factory=lambda: _env_int("MAX_URL_ATTEMPTS", 2))
    skip_ai_without_candidates: bool = field(default_factory=lambda: _env_bool("SKIP_AI_WITHOUT_CANDIDATES", True))
    respect_robots_txt: bool = field(default_factory=lambda: _env_bool("RESPECT_ROBOTS_TXT", True))
    block_private_networks: bool = field(default_factory=lambda: _env_bool("BLOCK_PRIVATE_NETWORKS", True))
    user_agent: str = field(
        default_factory=lambda: os.getenv(
            "SCRAPER_USER_AGENT",
            "Mozilla/5.0 (compatible; PublicityTonBot/1.0; public-contact-collector)",
        )
    )

    # Cuotas diarias
    auto_reset_daily_limits: bool = field(default_factory=lambda: _env_bool("AUTO_RESET_DAILY_LIMITS", True))
    quota_reset_timezone: str = field(default_factory=lambda: os.getenv("QUOTA_RESET_TIMEZONE", "UTC"))

    # Valores por defecto de proveedores
    gemini_base_url: str = field(
        default_factory=lambda: os.getenv(
            "GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta"
        ).rstrip("/")
    )
    gemini_default_model: str = field(
        default_factory=lambda: os.getenv("GEMINI_DEFAULT_MODEL", "gemini-flash-lite-latest")
    )
    dify_default_url: str = field(default_factory=lambda: os.getenv("DIFY_DEFAULT_URL", "https://api.dify.ai/v1"))
    coze_default_url: str = field(
        default_factory=lambda: os.getenv("COZE_DEFAULT_URL", "https://api.coze.com/v1/workflow/run")
    )

    # Clasificación por país y sector: completa en segundo plano, al arrancar, los contactos
    # guardados antes de que existiera (los nuevos se clasifican al guardarse)
    classify_backfill_on_startup: bool = field(
        default_factory=lambda: _env_bool("CLASSIFY_BACKFILL_ON_STARTUP", True)
    )
    # Rutas de envío: el motor corre siempre (salvo MAIL_ENGINE_ENABLED=false) pero solo envía
    # cuando se enciende desde el panel. Revisa cada MAIL_TICK_SECONDS.
    mail_engine_enabled: bool = field(default_factory=lambda: _env_bool("MAIL_ENGINE_ENABLED", True))
    mail_tick_seconds: int = field(default_factory=lambda: max(5, _env_int("MAIL_TICK_SECONDS", 15)))
    # Lector de la bandeja (IMAP): cada cuánto revisa los buzones y cuántos días mira hacia atrás
    # la primera vez (o si el servidor reinicia la numeración de la carpeta).
    mail_imap_poll_seconds: int = field(default_factory=lambda: max(30, _env_int("MAIL_IMAP_POLL_SECONDS", 120)))
    mail_imap_lookback_days: int = field(default_factory=lambda: min(max(_env_int("MAIL_IMAP_LOOKBACK_DAYS", 14), 1), 90))
    # Freno: pausa 24 h el buzón cuyos rebotes de las últimas 24 h superan este porcentaje
    # (solo cuando ya envió al menos MAIL_BOUNCE_MIN_SAMPLE correos en ese periodo).
    mail_max_bounce_rate: float = field(default_factory=lambda: min(max(_env_float("MAIL_MAX_BOUNCE_RATE", 0.05), 0.005), 1.0))
    mail_bounce_min_sample: int = field(default_factory=lambda: max(5, _env_int("MAIL_BOUNCE_MIN_SAMPLE", 20)))
    # Antes de escribir a un contacto nuevo, comprueba que su dominio recibe correo (registro MX).
    mail_verify_mx: bool = field(default_factory=lambda: _env_bool("MAIL_VERIFY_MX", True))

    # Nombre con el que se presenta la campaña en los chats (mensaje de WhatsApp, bienvenida, respuestas)
    brand_name: str = field(default_factory=lambda: os.getenv("BRAND_NAME", "CNS").strip() or "CNS")
    # Chats (app/chat): enlaces de WhatsApp y Telegram en los correos y recepción de mensajes.
    # WHATSAPP_NUMBER basta para los enlaces wa.me; el resto conecta la API oficial (Cloud API).
    whatsapp_number: str = field(default_factory=lambda: "".join(ch for ch in os.getenv("WHATSAPP_NUMBER", "") if ch.isdigit()))
    whatsapp_token: str = field(default_factory=lambda: os.getenv("WHATSAPP_TOKEN", "").strip())
    whatsapp_phone_number_id: str = field(default_factory=lambda: os.getenv("WHATSAPP_PHONE_NUMBER_ID", "").strip())
    whatsapp_app_secret: str = field(default_factory=lambda: os.getenv("WHATSAPP_APP_SECRET", "").strip())
    whatsapp_verify_token: str = field(default_factory=lambda: os.getenv("WHATSAPP_VERIFY_TOKEN", "").strip())
    whatsapp_api_version: str = field(default_factory=lambda: os.getenv("WHATSAPP_API_VERSION", "v23.0").strip() or "v23.0")
    telegram_bot_token: str = field(default_factory=lambda: os.getenv("TELEGRAM_BOT_TOKEN", "").strip())
    telegram_bot_username: str = field(default_factory=lambda: os.getenv("TELEGRAM_BOT_USERNAME", "").strip().lstrip("@"))
    telegram_webhook_secret: str = field(default_factory=lambda: os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip())
    # Horario para los mensajes que inicia la empresa (Ley 2300 de 2023, Colombia)
    chat_timezone: str = field(default_factory=lambda: os.getenv("CHAT_TIMEZONE", "America/Bogota").strip() or "America/Bogota")

    # Webhook
    max_contacts_per_ingest: int = field(default_factory=lambda: _env_int("MAX_CONTACTS_PER_INGEST", 5000))

    # Terminal en tiempo real (logs en memoria)
    log_level: str = field(default_factory=lambda: os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO")
    log_buffer_size: int = field(default_factory=lambda: max(100, _env_int("LOG_BUFFER_SIZE", 2000)))
    log_http_requests: bool = field(default_factory=lambda: _env_bool("LOG_HTTP_REQUESTS", True))


settings = Settings()


# --------------------------------------------------------------------------- #
# Clave del webhook (X-API-Key)
# --------------------------------------------------------------------------- #
def _read_key_file() -> str | None:
    try:
        value = settings.webhook_key_file.read_text(encoding="utf-8").strip()
        return value or None
    except FileNotFoundError:
        return None


def generate_webhook_key() -> str:
    return "pt_" + secrets.token_urlsafe(32)


def webhook_key_from_env() -> bool:
    return bool(settings.webhook_api_keys_env)


def get_webhook_api_keys() -> list[str]:
    """Devuelve las claves válidas para `X-API-Key`.

    Prioridad: variable `WEBHOOK_API_KEY` (admite varias separadas por coma).
    Si no existe, se usa (o se genera y persiste) una clave en `.webhook_api_key`.
    """
    if settings.webhook_api_keys_env:
        return list(settings.webhook_api_keys_env)
    key = _read_key_file()
    if key is None:
        key = generate_webhook_key()
        settings.webhook_key_file.parent.mkdir(parents=True, exist_ok=True)
        settings.webhook_key_file.write_text(key, encoding="utf-8")
    return [key]


def auth_secret_from_env() -> bool:
    return bool(settings.auth_jwt_secret_env)


def get_auth_secret() -> str:
    """Secreto con el que se firman los tokens de sesión (HS256).

    Prioridad: variable `AUTH_JWT_SECRET`. Si no existe, se genera uno y se guarda en
    `.auth_jwt_secret` (cómodo en local). En Railway el disco es efímero: define la variable
    o todas las sesiones se cerrarán en cada despliegue.
    """
    if settings.auth_jwt_secret_env:
        return settings.auth_jwt_secret_env
    try:
        value = settings.auth_secret_file.read_text(encoding="utf-8").strip()
        if value:
            return value
    except FileNotFoundError:
        pass
    value = secrets.token_urlsafe(48)
    settings.auth_secret_file.parent.mkdir(parents=True, exist_ok=True)
    settings.auth_secret_file.write_text(value, encoding="utf-8")
    return value


def get_optout_token_secret() -> bytes:
    """Secreto de los enlaces de baja (`OPTOUT_TOKEN_SECRET` o derivado del de sesión)."""
    if settings.optout_token_secret_env:
        return settings.optout_token_secret_env.encode()
    import hashlib
    import hmac as _hmac

    return _hmac.new(get_auth_secret().encode(), b"publicity-ton/optout-unsubscribe", hashlib.sha256).digest()


def rotate_webhook_key() -> str:
    if webhook_key_from_env():
        raise RuntimeError("La clave del webhook está definida por la variable WEBHOOK_API_KEY.")
    key = generate_webhook_key()
    settings.webhook_key_file.parent.mkdir(parents=True, exist_ok=True)
    settings.webhook_key_file.write_text(key, encoding="utf-8")
    return key
