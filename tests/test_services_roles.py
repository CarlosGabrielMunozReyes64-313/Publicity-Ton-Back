"""Servicios (agentes IA) compartidos entre usuarios: los ve cualquier cuenta aprobada.

- viewer: solo lectura (lista y detalle, con la clave enmascarada).
- operator y admin: también crean, editan, prueban, exportan e importan.
- Sin sesión, una cuenta pendiente o una suspendida no ven nada.
"""

from __future__ import annotations

import pytest

from app.config import settings
from tests.test_users_optout import PASSWORD, code, make_admin, make_user, register, user_id

ADMIN_KEY = "clave-admin-panel"
AGENT = {"name": "Gemini 1", "service_type": "gemini", "api_key": "AIza-secreta-123456", "batch_size": 15}


@pytest.fixture()
def protected():
    object.__setattr__(settings, "admin_api_key", ADMIN_KEY)
    try:
        yield
    finally:
        object.__setattr__(settings, "admin_api_key", "")


def test_any_approved_user_sees_the_same_services(client, protected):
    admin = make_admin(client)
    operator = make_user(client, admin, "ops@empresa.co", "operator")
    viewer = make_user(client, admin, "lector@empresa.co", "viewer")

    created = client.post("/api/services", json=AGENT, headers=admin)
    assert created.status_code == 201, created.text
    sid = created.json()["id"]

    for who in (admin, operator, viewer, {"X-Admin-Key": ADMIN_KEY}):
        listed = client.get("/api/services", headers=who)
        assert listed.status_code == 200, listed.text
        assert [s["name"] for s in listed.json()] == ["Gemini 1"]
        # La clave nunca sale completa en la lista
        assert listed.json()[0]["api_key_masked"] == "AIza••••••3456"
        assert "AIza-secreta-123456" not in listed.text
        assert client.get(f"/api/services/{sid}", headers=who).status_code == 200

    # Sin sesión no hay acceso
    assert client.get("/api/services").status_code == 401


def test_viewer_cannot_change_test_or_export_services(client, protected):
    admin = make_admin(client)
    viewer = make_user(client, admin, "lector@empresa.co", "viewer")
    sid = client.post("/api/services", json=AGENT, headers=admin).json()["id"]

    attempts = [
        ("post", "/api/services", {"json": {**AGENT, "name": "Otro"}}),
        ("put", f"/api/services/{sid}", {"json": {"name": "Cambiado"}}),
        ("patch", f"/api/services/{sid}", {"json": {"name": "Cambiado"}}),
        ("patch", f"/api/services/{sid}/toggle", {"json": {}}),
        ("post", f"/api/services/{sid}/reset-limit", {}),
        ("post", "/api/services/reset-all", {}),
        ("post", f"/api/services/{sid}/test", {}),
        ("post", "/api/services/test-config", {"json": {"service_type": "gemini", "api_key": "x"}}),
        ("get", "/api/services/export", {}),
        ("post", "/api/services/import", {"json": {"services": []}}),
        ("delete", f"/api/services/{sid}", {}),
    ]
    for method, path, kwargs in attempts:
        response = getattr(client, method)(path, headers=viewer, **kwargs)
        assert response.status_code == 403, (method, path, response.text)
        assert code(response) == "FORBIDDEN_ROLE"

    # Nada cambió
    listed = client.get("/api/services", headers=admin).json()
    assert [(s["name"], s["is_active"]) for s in listed] == [("Gemini 1", True)]

    # El resto del panel sigue reservado a admin y operator
    assert client.get("/api/stats", headers=viewer).status_code == 403
    assert client.get("/api/contacts", headers=viewer).status_code == 403


def test_operator_manages_services_and_admin_controls_access(client, protected):
    admin = make_admin(client)
    operator = make_user(client, admin, "ops@empresa.co", "operator")
    created = client.post("/api/services", json=AGENT, headers=operator)
    assert created.status_code == 201, created.text
    sid = created.json()["id"]
    assert client.patch(f"/api/services/{sid}/toggle", json={"is_active": False}, headers=operator).status_code == 200
    assert client.get("/api/services/export", headers=operator).status_code == 200

    # Solicitud pendiente: no entra ni ve los agentes hasta que el admin la apruebe
    register(client, "nuevo@empresa.co")
    login = client.post("/api/auth/login", json={"email": "nuevo@empresa.co", "password": PASSWORD})
    assert login.status_code == 403 and code(login) == "PENDING_APPROVAL"
    uid = user_id(client, admin, "nuevo@empresa.co")
    # Solo el admin aprueba (un operator no puede)
    assert client.post(f"/api/users/{uid}/approve", json={"role": "viewer"}, headers=operator).status_code == 403
    assert client.post(f"/api/users/{uid}/approve", json={"role": "viewer"}, headers=admin).status_code == 200
    token = client.post("/api/auth/login", json={"email": "nuevo@empresa.co", "password": PASSWORD}).json()
    viewer = {"Authorization": f"Bearer {token['access_token']}"}
    assert [s["name"] for s in client.get("/api/services", headers=viewer).json()] == ["Gemini 1"]

    # Al suspenderla, su sesión deja de ver los agentes de inmediato
    assert client.post(f"/api/users/{uid}/deactivate", headers=admin).status_code == 200
    blocked = client.get("/api/services", headers=viewer)
    assert blocked.status_code in (401, 403)
