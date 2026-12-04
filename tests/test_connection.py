LAN_ORIGIN = "http://192.168.1.50:5173"


def test_cors_allows_local_and_lan_origins(client):
    for origin in ("http://localhost:3000", "http://127.0.0.1:5174", LAN_ORIGIN, "http://mi-pc.local:5173"):
        r = client.options(
            "/api/health",
            headers={"Origin": origin, "Access-Control-Request-Method": "GET", "Access-Control-Request-Headers": "x-admin-key"},
        )
        assert r.status_code == 200, origin
        assert r.headers["access-control-allow-origin"] == origin
    r = client.get("/api/contacts/export", params={"format": "csv"}, headers={"Origin": LAN_ORIGIN})
    assert r.headers["access-control-allow-origin"] == LAN_ORIGIN
    assert "content-disposition" in r.headers["access-control-expose-headers"].lower()


def test_cors_rejects_unknown_origin(client):
    r = client.options(
        "/api/health", headers={"Origin": "https://sitio-desconocido.example", "Access-Control-Request-Method": "GET"}
    )
    assert r.status_code == 400
    assert "access-control-allow-origin" not in r.headers


def test_private_network_preflight(client):
    r = client.options(
        "/api/logs/stream",
        headers={
            "Origin": LAN_ORIGIN,
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Private-Network": "true",
        },
    )
    assert r.status_code == 200
    assert r.headers.get("access-control-allow-private-network") == "true"


def test_meta_exposes_connection_info(client):
    meta = client.get("/api/meta").json()
    assert meta["server_time"].endswith("Z")
    assert "origins" in meta["cors"] and meta["cors"]["allow_all"] is False
    # Campos previos intactos
    assert {"admin_auth_enabled", "origins", "service_types", "defaults"} <= meta.keys()


def test_service_test_config_without_saving(client):
    bad = client.post("/api/services/test-config", json={"service_type": "gemini"})
    assert bad.status_code == 422

    r = client.post(
        "/api/services/test-config",
        json={"service_type": "n8n", "endpoint_url": "http://127.0.0.1:9/webhook/prueba"},
    )
    body = r.json()
    assert r.status_code == 200 and body["ok"] is False and body["status"] == "error"
    assert body["service_id"] is None
    assert client.get("/api/services").json() == []


def test_service_test_config_reuses_stored_key(client):
    svc = client.post(
        "/api/services", json={"name": "Gemini guardado", "service_type": "gemini", "api_key": "AIza-guardada-123456"}
    ).json()
    r = client.post(
        "/api/services/test-config",
        json={"service_type": "gemini", "service_id": svc["id"], "endpoint_url": "http://127.0.0.1:9/v1beta"},
    )
    assert r.status_code == 200  # sin 422: se reutilizó la clave guardada
    assert r.json()["service_id"] == svc["id"] and r.json()["ok"] is False
