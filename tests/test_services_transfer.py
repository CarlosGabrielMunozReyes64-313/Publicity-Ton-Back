"""Exportar / importar la configuración de los agentes (botones del panel)."""

from sqlalchemy import select

from app.database import SessionLocal
from app.models import AuditEvent

AGENTS = [
    {"name": "Gemini 1", "service_type": "gemini", "api_key": "AIza-uno-123456", "batch_size": 15, "priority": 0},
    {"name": "Gemini 2", "service_type": "gemini", "api_key": "AIza-dos-123456", "batch_size": 15, "priority": 1},
    {"name": "n8n 6", "service_type": "n8n", "endpoint_url": "https://x.app.n8n.cloud/webhook/abc", "priority": 5},
    {
        "name": "Coze 8",
        "service_type": "coze",
        "api_key": "pat_secreto_coze",
        "model_name": "7716412971740479541",
        "priority": 7,
        "is_active": False,
    },
]


def _seed(client):
    for agent in AGENTS:
        assert client.post("/api/services", json=agent).status_code == 201


def _export(client, **params):
    r = client.get("/api/services/export", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def _import(client, document, **extra):
    return client.post("/api/services/import", json={**document, **extra})


def _list(client):
    return client.get("/api/services").json()


def test_export_includes_full_keys_and_config(client):
    _seed(client)
    doc = _export(client)
    assert doc["format"] == "publicity-ton/agent-services" and doc["version"] == 1
    assert doc["includes_api_keys"] is True
    assert [s["name"] for s in doc["services"]] == ["Gemini 1", "Gemini 2", "n8n 6", "Coze 8"]
    coze = doc["services"][3]
    assert coze["api_key"] == "pat_secreto_coze" and coze["model_name"] == "7716412971740479541"
    assert coze["is_active"] is False and coze["priority"] == 7
    # Sin contadores ni estado de cuota en el archivo
    assert "requests_count" not in coze and "daily_limit_reached" not in coze

    no_keys = _export(client, include_keys="false")
    assert no_keys["includes_api_keys"] is False
    assert all(s["api_key"] is None for s in no_keys["services"])


def test_import_same_file_does_not_duplicate(client):
    _seed(client)
    doc = _export(client)
    doc["connection"] = {"api_base": "https://backend.example", "admin_key": "adm_x"}  # lo añade el panel
    r = _import(client, doc)
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["created"], body["updated"], body["unchanged"], body["deleted"]) == (0, 0, 4, 0)
    assert len(_list(client)) == 4


def test_import_into_empty_backend_restores_everything(client):
    _seed(client)
    doc = _export(client)
    for svc in _list(client):
        assert client.delete(f"/api/services/{svc['id']}").status_code == 204

    body = _import(client, doc).json()
    assert body["created"] == 4 and all(item["id"] for item in body["items"])
    restored = _export(client)
    assert restored["services"] == doc["services"]  # claves, turnos, lotes y estado idénticos


def test_import_updates_changed_agents_and_keeps_keys_when_missing(client):
    _seed(client)
    doc = _export(client, include_keys="false")
    target = next(s for s in _list(client) if s["name"] == "Gemini 2")
    client.put(f"/api/services/{target['id']}", json={"batch_size": 3, "name": "Gemini Dos"})

    # Gemini 2 ya no existe con ese nombre y el archivo no trae claves: se crea uno nuevo... sin clave → error
    r = _import(client, doc)
    assert r.status_code == 422
    assert any("Gemini 2" in e for e in r.json()["detail"])
    assert len(_list(client)) == 4  # nada cambió (todo o nada)

    # Con claves, el agente renombrado se reconoce por su clave y vuelve a su configuración
    full = _export(client)
    full["services"][1].update({"name": "Gemini 2", "batch_size": 15})
    body = _import(client, full).json()
    renamed = next(i for i in body["items"] if i["name"] == "Gemini 2")
    assert renamed["action"] == "updated" and set(renamed["changes"]) == {"name", "batch_size"}
    assert len(_list(client)) == 4

    # Un archivo sin claves actualiza la configuración y conserva las claves guardadas
    no_keys = _export(client, include_keys="false")
    no_keys["services"][0]["batch_size"] = 7
    item = _import(client, no_keys).json()["items"][0]
    assert item["action"] == "updated" and item["changes"] == ["batch_size"]
    assert _export(client)["services"][0]["api_key"] == "AIza-uno-123456"


def test_replace_mode_and_dry_run(client):
    _seed(client)
    doc = _export(client)
    doc["services"] = doc["services"][:2]

    preview = _import(client, doc, mode="replace", dry_run=True).json()
    assert preview["dry_run"] is True and preview["deleted"] == 2
    assert len(_list(client)) == 4  # la vista previa no toca nada

    done = _import(client, doc, mode="replace").json()
    assert (done["unchanged"], done["deleted"]) == (2, 2)
    assert [s["name"] for s in _list(client)] == ["Gemini 1", "Gemini 2"]


def test_import_rejects_foreign_files_and_records_audit(client):
    assert _import(client, {"format": "otra-cosa", "services": []}).status_code == 422
    assert _import(client, {"format": "publicity-ton/agent-services", "version": 99, "services": []}).status_code == 422
    assert _import(client, {"contacts": []}).status_code == 422

    _seed(client)
    doc = _export(client)
    _import(client, doc)
    with SessionLocal() as db:
        actions = db.execute(select(AuditEvent.action, AuditEvent.summary)).all()
    names = [a for a, _ in actions]
    assert "services.export" in names and "services.import" in names
    # La bitácora nunca guarda claves
    assert not any("AIza" in (summary or "") or "pat_" in (summary or "") for _, summary in actions)
