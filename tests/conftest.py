"""Configuración de pruebas: base de datos temporal y clave de webhook fija."""

import os
import tempfile
from pathlib import Path

import pytest

_TMP = Path(tempfile.mkdtemp(prefix="publicity_ton_tests_"))
os.environ["DATABASE_URL"] = f"sqlite:///{(_TMP / 'test.db').as_posix()}"
os.environ["WEBHOOK_API_KEY"] = "test-webhook-key"
os.environ["ADMIN_API_KEY"] = ""
os.environ["BLOCK_PRIVATE_NETWORKS"] = "false"

from fastapi.testclient import TestClient  # noqa: E402

from app.database import Base, engine  # noqa: E402
from app.main import app  # noqa: E402

HEADERS = {"X-API-Key": "test-webhook-key"}


@pytest.fixture()
def client():
    Base.metadata.drop_all(bind=engine)
    with TestClient(app) as test_client:
        yield test_client
