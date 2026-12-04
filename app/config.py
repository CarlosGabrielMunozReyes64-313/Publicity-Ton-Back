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

    # Base de datos común
    database_url: str = field(
        default_factory=lambda: os.getenv(
            "DATABASE_URL", f"sqlite:///{(BASE_DIR / 'contacts_storage.db').as_posix()}"
        )
    )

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


def rotate_webhook_key() -> str:
    if webhook_key_from_env():
        raise RuntimeError("La clave del webhook está definida por la variable WEBHOOK_API_KEY.")
    key = generate_webhook_key()
    settings.webhook_key_file.parent.mkdir(parents=True, exist_ok=True)
    settings.webhook_key_file.write_text(key, encoding="utf-8")
    return key
