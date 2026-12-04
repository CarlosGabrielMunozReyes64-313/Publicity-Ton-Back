import json
import threading

from app.core.logbus import logbus
from tests.conftest import HEADERS


def test_logs_capture_webhook_and_http(client):
    client.delete("/api/logs")
    r = client.post(
        "/api/webhook/ingest",
        json={"service_origin": "gemini", "contacts": [{"email": "log@empresa.co"}]},
        headers=HEADERS,
    )
    assert r.status_code == 200
    client.post("/api/webhook/ingest", json={"contacts": []}, headers={"X-API-Key": "mala"})

    page = client.get("/api/logs").json()
    categories = {item["category"] for item in page["items"]}
    assert {"webhook", "http"} <= categories
    messages = " ".join(item["message"] for item in page["items"])
    assert "Ingesta gemini" in messages
    assert "X-API-Key inválida" in messages
    assert all(item["source"] == "backend" for item in page["items"])

    warns = client.get("/api/logs", params={"level": "WARN", "category": "webhook"}).json()["items"]
    assert warns and all(i["level"] == "WARN" and i["category"] == "webhook" for i in warns)

    since = page["last_id"]
    client.post("/api/services", json={"name": "Gemini log", "service_type": "gemini", "api_key": "AIza-123456789"})
    newer = client.get("/api/logs", params={"since_id": since}).json()["items"]
    assert newer and all(i["id"] > since for i in newer)
    assert any(i["category"] == "services" for i in newer)


def test_logs_clear(client):
    client.post("/api/webhook/ingest", json={"contacts": [{"email": "x@empresa.co"}]}, headers=HEADERS)
    cleared = client.delete("/api/logs").json()["cleared"]
    assert cleared >= 1
    items = client.get("/api/logs").json()["items"]
    assert len(items) <= 2 and any("limpiada" in i["message"] for i in items)


def test_logs_stream_sends_backlog(client):
    client.post("/api/webhook/ingest", json={"contacts": [{"email": "sse@empresa.co"}]}, headers=HEADERS)
    # TestClient espera el cuerpo completo: se cierra el stream poco después de abrirlo
    timer = threading.Timer(0.6, logbus.close_subscribers)
    timer.start()
    try:
        response = client.get("/api/logs/stream", params={"backlog": 50})
    finally:
        timer.cancel()
    assert response.headers["content-type"].startswith("text/event-stream")
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    assert any(e["category"] == "webhook" and "Ingesta" in e["message"] for e in events)
    assert "retry: 3000" in response.text
