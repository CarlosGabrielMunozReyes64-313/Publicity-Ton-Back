from tests.conftest import HEADERS


def test_webhook_requires_key(client):
    assert client.post("/api/webhook/ingest", json={"contacts": []}).status_code == 401
    assert client.post("/api/webhook/ingest", json={"contacts": []}, headers={"X-API-Key": "x"}).status_code == 401


def test_webhook_dedup_rules(client):
    payload = {
        "service_origin": "gemini",
        "contacts": [
            {"email": "Info@Empresa.com", "phone": "+57 300 123 4567"},
            {"email": "info@empresa.com"},  # email ya existe -> duplicado
            {"phone": "+573001234567"},  # teléfono ya existe -> duplicado
            {"email": "info@empresa.com", "phone": "+57 300 123 4567"},  # combinación repetida
            {"email": "otra@empresa.com", "phone": "+573001234567"},  # combinación nueva
            {"email": "invalido"},
        ],
    }
    r = client.post("/api/webhook/ingest", json=payload, headers=HEADERS)
    assert r.status_code == 200
    body = r.json()
    assert body["service_origin"] == "gemini"
    assert body["saved"] == 2
    assert body["ignored_duplicates"] == 3
    assert body["invalid"] == 1

    again = client.post("/api/webhook/ingest", json=payload, headers=HEADERS).json()
    assert again["saved"] == 0 and again["ignored_duplicates"] == 5


def test_webhook_flexible_payloads(client):
    r = client.post(
        "/api/webhook/ingest?service_origin=n8n",
        json=[{"correo": "a@empresa.co"}, {"telefono": 3001112233}],
        headers=HEADERS,
    )
    assert r.json()["service_origin"] == "n8n" and r.json()["saved"] == 2
    r = client.post(
        "/api/webhook/ingest",
        json={"service_origin": "Make", "contacts": '[{"email": "b@empresa.co"}]'},
        headers=HEADERS,
    )
    assert r.json()["service_origin"] == "make" and r.json()["saved"] == 1
    r = client.post(
        "/api/webhook/ingest",
        json={"contacts": [{"email": "c@empresa.co"}], "dry_run": True},
        headers={**HEADERS, "X-Service-Origin": "botpress"},
    )
    assert r.json()["service_origin"] == "botpress" and r.json()["saved"] == 1
    assert client.get("/api/stats").json()["total_contacts"] == 3


def test_stats_and_contacts(client):
    client.post(
        "/api/webhook/ingest",
        json={"service_origin": "dify", "contacts": [{"email": "x@empresa.co", "source_url": "https://empresa.co"}]},
        headers=HEADERS,
    )
    stats = client.get("/api/stats").json()
    assert stats["by_origin"]["dify"] == 1 and stats["by_origin"]["gemini"] == 0
    page = client.get("/api/contacts", params={"q": "empresa.co", "service_origin": "dify"}).json()
    assert page["total"] == 1 and page["items"][0]["email"] == "x@empresa.co"
    csv_text = client.get("/api/contacts/export", params={"format": "csv"}).text
    assert "x@empresa.co" in csv_text
    assert client.get("/api/contacts/export", params={"format": "json"}).json()[0]["service_origin"] == "dify"


def test_services_crud(client):
    bad = client.post("/api/services", json={"name": "G", "service_type": "gemini"})
    assert bad.status_code == 422
    r = client.post("/api/services", json={"name": "Gemini 1", "service_type": "gemini", "api_key": "AIza-test-123456"})
    assert r.status_code == 201
    svc = r.json()
    assert svc["batch_size"] == 10 and svc["model_name"] and svc["api_key_masked"].startswith("AIza")
    assert "api_key" not in svc
    sid = svc["id"]
    assert client.patch(f"/api/services/{sid}/toggle").json()["is_active"] is False
    assert client.put(f"/api/services/{sid}", json={"batch_size": 5, "is_active": True}).json()["batch_size"] == 5
    assert client.post(f"/api/services/{sid}/reset-limit").json()["status"] == "active"
    assert client.delete(f"/api/services/{sid}").status_code == 204
    assert client.get(f"/api/services/{sid}").status_code == 404


def test_scrape_status_idle(client):
    status = client.get("/api/scrape/status").json()
    assert status["status"] in {"idle", "completed", "stopped", "exhausted", "failed"}
    assert client.post("/api/scrape/start", json={"urls": "sin urls"}).status_code == 422


def test_webhook_nested_contacts_object(client):
    r = client.post(
        "/api/webhook/ingest?service_origin=dify",
        json={"contacts": {"contacts": [{"email": "n@empresa.co"}]}},
        headers=HEADERS,
    )
    assert r.json()["saved"] == 1 and r.json()["service_origin"] == "dify"
