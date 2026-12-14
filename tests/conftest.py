"""Configuración de pruebas.

Por defecto usa una base SQLite temporal. Para probar contra PostgreSQL real:

    TEST_DATABASE_URL=postgresql://usuario:clave@localhost/pt_test pytest
    # lista de exclusión en otra base (modo "database", sin triggers entre bloques):
    TEST_OPTOUT_DATABASE_URL=postgresql://usuario:clave@localhost/pt_optout pytest

¡Ojo! Las pruebas BORRAN las tablas de esas bases: usa bases exclusivas para pruebas.
"""

import os
import tempfile
from pathlib import Path

import pytest

_TMP = Path(tempfile.mkdtemp(prefix="publicity_ton_tests_"))
os.environ["DATABASE_URL"] = os.getenv("TEST_DATABASE_URL") or f"sqlite:///{(_TMP / 'test.db').as_posix()}"
os.environ["OPTOUT_DATABASE_URL"] = os.getenv("TEST_OPTOUT_DATABASE_URL", "")
os.environ["WEBHOOK_API_KEY"] = "test-webhook-key"
os.environ["ADMIN_API_KEY"] = ""
os.environ["AUTH_JWT_SECRET"] = "test-secret-" + "x" * 40
os.environ["BLOCK_PRIVATE_NETWORKS"] = "false"
os.environ["OPTOUT_PUBLIC_UNSUBSCRIBE_ENABLED"] = "true"
os.environ["SUPPRESSION_WEBHOOK_SECRET"] = "test-suppression-secret-" + "s" * 20
os.environ["OPTOUT_DOMAIN_CACHE_SECONDS"] = "60"
os.environ["CLASSIFY_BACKFILL_ON_STARTUP"] = "false"  # las pruebas llaman a classify_existing directamente
os.environ["MAIL_ENGINE_ENABLED"] = "false"  # las pruebas llaman a mail.engine.run_once directamente
os.environ["MAIL_VERIFY_MX"] = "false"  # sin consultas DNS reales; test_mail_inbox lo prueba aparte

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import text  # noqa: E402

from app.database import Base, OptoutBase, engine, is_postgres, optout_engine  # noqa: E402
from app.main import app  # noqa: E402
from app.routers.auth import reset_rate_limits  # noqa: E402

HEADERS = {"X-API-Key": "test-webhook-key"}


def reset_database() -> None:
    """Deja ambas bases vacías; el lifespan de la app vuelve a crear todo."""
    from app import models, models_optout  # noqa: F401

    if is_postgres(engine):
        with engine.begin() as conn:
            conn.execute(text("DROP VIEW IF EXISTS public.v_marketing_sendable_contacts"))
            conn.execute(text("DROP SCHEMA IF EXISTS optout CASCADE"))
            for table in reversed(Base.metadata.sorted_tables):
                conn.execute(text(f'DROP TABLE IF EXISTS "{table.name}" CASCADE'))
    else:
        Base.metadata.drop_all(bind=engine)
    if is_postgres(optout_engine):
        with optout_engine.begin() as conn:
            conn.execute(text("DROP SCHEMA IF EXISTS optout CASCADE"))
    else:
        OptoutBase.metadata.drop_all(bind=optout_engine)


@pytest.fixture()
def client():
    from app.crm.routers.suppressions import reset_public_limiter
    from app.crm.suppression import invalidate_cache

    reset_database()
    reset_rate_limits()
    reset_public_limiter()
    invalidate_cache()
    with TestClient(app) as test_client:
        yield test_client
