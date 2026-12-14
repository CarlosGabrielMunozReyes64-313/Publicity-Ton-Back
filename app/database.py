"""Motores SQLAlchemy, sesiones e inicialización de las dos estructuras de datos.

Bloque 1 · base principal (`DATABASE_URL`)
    `engine` / `SessionLocal` / `get_db`
    Tablas del scraper (contacts, agent_services), usuarios registrados (app_users) y
    contactos empresariales (company_contacts).

Bloque 2 · lista de exclusión (`OPTOUT_DATABASE_URL`, por defecto la misma base)
    `optout_engine` / `OptoutSessionLocal` / `get_optout_db`
    Tabla `optout.excluded_contacts` con conexión (pool) propia.

En PostgreSQL las tablas nuevas, sus restricciones y triggers los crea
`sql/postgres_schema.sql` (idempotente). SQLAlchemy solo crea las tablas del scraper.
En SQLite (desarrollo local sin PostgreSQL) todo se crea con SQLAlchemy y la propagación
de exclusiones la hace la aplicación (app/core/optout.py).
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import BASE_DIR, safe_database_url, settings
from app.core.logbus import get_logger

log = get_logger("database")

SQL_SCHEMA_FILE = BASE_DIR / "sql" / "postgres_schema.sql"

# Tablas de la base principal cuyo DDL vive en sql/postgres_schema.sql (en PostgreSQL)
SQL_MANAGED_TABLES = frozenset({"app_users", "company_contacts", "audit_events"})
OPTOUT_SCHEMA = "optout"

# Número fijo para pg_advisory_xact_lock: dos réplicas arrancando a la vez no aplican
# el esquema simultáneamente.
_SCHEMA_LOCK_KEY = 727_274_001


def _sqlite_pragmas(dbapi_connection, _record) -> None:  # pragma: no cover - trivial
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


def _make_engine(url: str, *, application_name: str, pool_size: int, max_overflow: int) -> Engine:
    if url.startswith("sqlite"):
        sqlite_engine = create_engine(
            url,
            connect_args={"check_same_thread": False, "timeout": 30},
            pool_pre_ping=True,
        )
        event.listen(sqlite_engine, "connect", _sqlite_pragmas)
        return sqlite_engine

    connect_args: dict = {"connect_timeout": 10, "application_name": application_name}
    if settings.db_pgbouncer:
        # PgBouncer en modo transacción no admite sentencias preparadas del lado del servidor
        connect_args["prepare_threshold"] = None
    return create_engine(
        url,
        pool_pre_ping=True,  # descarta conexiones cortadas (reinicios del servicio Postgres)
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_recycle=1800,
        pool_timeout=30,
        connect_args=connect_args,
    )


def _same_database(url_a: str, url_b: str) -> bool:
    a, b = make_url(url_a), make_url(url_b)
    if a.get_backend_name() != b.get_backend_name():
        return False
    if a.get_backend_name() == "sqlite":
        return (a.database or "") == (b.database or "")
    return (a.host, a.port or 5432, a.database) == (b.host, b.port or 5432, b.database)


# --------------------------------------------------------------------------- #
# Bloque 1 · base principal
# --------------------------------------------------------------------------- #
engine: Engine = _make_engine(
    settings.database_url,
    application_name="publicity-ton",
    pool_size=settings.db_pool_size,
    max_overflow=settings.db_max_overflow,
)
SessionLocal = sessionmaker(bind=engine, autoflush=True, autocommit=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


# --------------------------------------------------------------------------- #
# Bloque 2 · lista de exclusión (conexión propia)
# --------------------------------------------------------------------------- #
OPTOUT_SHARES_MAIN_DATABASE: bool = _same_database(settings.database_url, settings.resolved_optout_database_url)

_optout_base_engine: Engine = _make_engine(
    settings.resolved_optout_database_url,
    application_name="publicity-ton-optout",
    pool_size=settings.optout_db_pool_size,
    max_overflow=settings.optout_db_pool_size,
)
# SQLite no tiene esquemas: allí la tabla `optout.excluded_contacts` se llama `excluded_contacts`
optout_engine: Engine = (
    _optout_base_engine.execution_options(schema_translate_map={OPTOUT_SCHEMA: None})
    if _optout_base_engine.dialect.name == "sqlite"
    else _optout_base_engine
)
OptoutSessionLocal = sessionmaker(bind=optout_engine, autoflush=True, autocommit=False, expire_on_commit=False)


class OptoutBase(DeclarativeBase):
    """Base declarativa propia: sus tablas se crean solo en la conexión del bloque 2."""


# --------------------------------------------------------------------------- #
# Dependencias de FastAPI y utilidades
# --------------------------------------------------------------------------- #
def get_db() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def get_optout_db() -> Iterator[Session]:
    db = OptoutSessionLocal()
    try:
        yield db
    finally:
        db.close()


@contextmanager
def optout_session() -> Iterator[Session]:
    """Sesión de la lista de exclusión fuera de una petición (CLI, tareas, futuro envío)."""
    db = OptoutSessionLocal()
    try:
        yield db
    finally:
        db.close()


def is_postgres(target: Engine | None = None) -> bool:
    return (target or engine).dialect.name == "postgresql"


def triggers_link_blocks() -> bool:
    """True si los triggers de sql/postgres_schema.sql (sección `link`) unen ambos bloques."""
    return is_postgres(engine) and OPTOUT_SHARES_MAIN_DATABASE


def describe_layout() -> dict:
    return {
        "main": safe_database_url(settings.database_url),
        "optout": safe_database_url(settings.resolved_optout_database_url),
        "dialect": engine.dialect.name,
        "optout_mode": (
            "schema"  # mismo servidor y misma base: esquema `optout` + triggers
            if OPTOUT_SHARES_MAIN_DATABASE
            else "database"  # base separada: propagación desde la aplicación
        ),
        "db_triggers": triggers_link_blocks(),
    }


# --------------------------------------------------------------------------- #
# Esquema PostgreSQL (sql/postgres_schema.sql)
# --------------------------------------------------------------------------- #
_SECTION_RE = re.compile(r"^--\s*@section\s+(\w+)\s*$", re.MULTILINE)


def load_sql_sections() -> dict[str, str]:
    """Divide el script en secciones según las líneas `-- @section <nombre>`."""
    script = SQL_SCHEMA_FILE.read_text(encoding="utf-8")
    matches = list(_SECTION_RE.finditer(script))
    sections: dict[str, str] = {}
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(script)
        sections[match.group(1)] = script[match.end() : end]
    return sections


def _run_sql(target: Engine, names: list[str]) -> None:
    sections = load_sql_sections()
    missing = [name for name in names if name not in sections]
    if missing:
        raise RuntimeError(f"Faltan secciones en {SQL_SCHEMA_FILE.name}: {', '.join(missing)}")
    script = "\n".join(sections[name] for name in names)
    with target.begin() as conn:
        conn.exec_driver_sql(f"SELECT pg_advisory_xact_lock({_SCHEMA_LOCK_KEY})")
        conn.exec_driver_sql("SET LOCAL client_min_messages = warning")
        # Varias sentencias y funciones $$...$$: se envían tal cual con el cursor del driver
        raw = conn.connection.driver_connection
        with raw.cursor() as cursor:  # type: ignore[union-attr]
            cursor.execute(script)


def apply_postgres_schema() -> list[str]:
    """Aplica el script en la(s) base(s) PostgreSQL configuradas. Devuelve lo aplicado."""
    applied: list[str] = []
    main_pg = is_postgres(engine)
    optout_pg = is_postgres(optout_engine)
    if main_pg and OPTOUT_SHARES_MAIN_DATABASE:
        _run_sql(engine, ["common", "app", "optout", "link"])
        applied.append("principal: common + app + optout + link (triggers entre bloques)")
        return applied
    if main_pg:
        _run_sql(engine, ["common", "app"])
        applied.append("principal: common + app")
    if optout_pg:
        _run_sql(optout_engine, ["common", "optout"])
        applied.append("exclusión: common + optout (base separada, sin triggers entre bloques)")
    return applied


def init_db(apply_schema: bool | None = None) -> None:
    """Crea/actualiza las estructuras de datos de forma idempotente.

    `apply_schema=None` respeta DB_AUTO_MIGRATE; la CLI pasa False porque ya lo aplicó.
    """
    from app import models, models_optout  # noqa: F401  (registra los modelos)
    from app.mail import models as mail_models  # noqa: F401  (rutas de envío)
    from app.chat import models as chat_models  # noqa: F401  (chats de WhatsApp y Telegram)

    if settings.db_auto_migrate if apply_schema is None else apply_schema:
        for line in apply_postgres_schema():
            log.info("Esquema PostgreSQL aplicado (%s)", line)

    main_tables = [
        table
        for table in Base.metadata.sorted_tables
        if not (is_postgres(engine) and table.name in SQL_MANAGED_TABLES)
    ]
    Base.metadata.create_all(bind=engine, tables=main_tables)
    if not is_postgres(optout_engine):
        OptoutBase.metadata.create_all(bind=optout_engine)
    _add_missing_columns()
    _add_missing_optout_columns()
    _ensure_indexes()
    _warn_if_schema_missing()


def _add_missing_optout_columns() -> None:
    """SQLite / base separada sin script: añade a excluded_contacts las columnas del módulo CRM."""
    if is_postgres(optout_engine):
        return  # en PostgreSQL las añade sql/postgres_schema.sql (ALTER TABLE ... IF NOT EXISTS)
    from app.models_optout import ExcludedContact

    table = ExcludedContact.__table__
    inspector = inspect(optout_engine)
    if not inspector.has_table(table.name):
        return
    existing = {col["name"] for col in inspector.get_columns(table.name)}
    with optout_engine.begin() as conn:
        for column in table.columns:
            if column.name not in existing:
                col_type = column.type.compile(dialect=optout_engine.dialect)
                conn.execute(text(f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" {col_type}'))


def _ensure_indexes() -> None:
    """Índices de columnas añadidas después (create_all no los crea en tablas existentes)."""
    statements = [
        "CREATE INDEX IF NOT EXISTS ix_contacts_suppressed_at ON contacts (suppressed_at)",
        "CREATE INDEX IF NOT EXISTS ix_contacts_country ON contacts (country)",
        "CREATE INDEX IF NOT EXISTS ix_contacts_sector ON contacts (sector)",
        "CREATE INDEX IF NOT EXISTS ix_mail_events_message_id ON mail_events (message_id)",
    ]
    if not is_postgres(optout_engine):
        statements_optout = ["CREATE INDEX IF NOT EXISTS ix_excluded_contacts_phone_key ON excluded_contacts (phone_key)"]
        with optout_engine.begin() as conn:
            for statement in statements_optout:
                conn.execute(text(statement))
    with engine.begin() as conn:
        for statement in statements:
            conn.execute(text(statement))


def _warn_if_schema_missing() -> None:
    if not is_postgres(engine) and not is_postgres(optout_engine):
        return
    missing: list[str] = []
    if is_postgres(engine):
        names = set(inspect(engine).get_table_names())
        missing += [f"public.{name}" for name in sorted(SQL_MANAGED_TABLES - names)]
    if is_postgres(optout_engine) and not inspect(optout_engine).has_table("excluded_contacts", schema=OPTOUT_SCHEMA):
        missing.append("optout.excluded_contacts")
    if missing:
        log.error(
            "Faltan tablas %s. Ejecuta `python -m app.cli db-init` (o activa DB_AUTO_MIGRATE).",
            ", ".join(missing),
        )


def _add_missing_columns() -> None:
    """Migración mínima: añade columnas declaradas que falten en tablas existentes del scraper."""
    inspector = inspect(engine)
    postgres = is_postgres(engine)
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if postgres and table.name in SQL_MANAGED_TABLES:
                continue  # su estructura la gestiona sql/postgres_schema.sql
            if not inspector.has_table(table.name):
                continue
            existing = {col["name"] for col in inspector.get_columns(table.name)}
            for column in table.columns:
                if column.name in existing:
                    continue
                col_type = column.type.compile(dialect=engine.dialect)
                default_sql = ""
                server_default = getattr(column.server_default, "arg", None)
                if server_default is not None and hasattr(server_default, "text"):
                    default_sql = f" DEFAULT {server_default.text}"
                elif column.default is not None and getattr(column.default, "is_scalar", False):
                    value = column.default.arg
                    if isinstance(value, bool):
                        # PostgreSQL no acepta 1/0 como booleano; SQLite sí acepta TRUE/FALSE
                        default_sql = f" DEFAULT {'TRUE' if value else 'FALSE'}"
                    elif isinstance(value, (int, float)):
                        default_sql = f" DEFAULT {value}"
                    elif isinstance(value, str):
                        safe = value.replace("'", "''")
                        default_sql = f" DEFAULT '{safe}'"
                conn.execute(text(f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" {col_type}{default_sql}'))
