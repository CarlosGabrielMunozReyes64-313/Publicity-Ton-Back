"""Rutas de envío: orden de envío, ramas por botón, «si no responde», bajas, rebotes y límites."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import pytest
from sqlalchemy import select

from app.config import settings
from app.core.optout import register_exclusion
from app.crm.audit import Actor
from app.database import SessionLocal, optout_session
from app.mail import engine, smtp
from app.mail.links import make_button_token, read_button_token
from app.mail.models import MailEnrollment, MailEvent, MailSender
from app.mail.sealing import seal, unseal
from app.models import Contact

# Fechas en el futuro: los clics por la API usan la hora real, que debe quedar antes que estas
MONDAY_10_BOGOTA = datetime(2030, 1, 7, 15, 0, tzinfo=timezone.utc)
SATURDAY_10_BOGOTA = datetime(2030, 1, 12, 15, 0, tzinfo=timezone.utc)


@pytest.fixture()
def outbox(monkeypatch):
    sent: list = []

    def fake_transport(config, message):
        sent.append(message)

    monkeypatch.setattr(engine, "transport", fake_transport)
    object.__setattr__(settings, "public_base_url", "http://testserver")
    engine.state.empty_until.clear()
    yield sent
    object.__setattr__(settings, "public_base_url", "")


def _sender(client, **overrides) -> dict:
    payload = {
        "name": "Ventas 1",
        "from_email": "ventas@envios.parze.co",
        "from_name": "Gabriel de Parze",
        "smtp_host": "localhost",
        "smtp_port": 1025,
        "smtp_security": "none",
        "daily_limit": 50,
        "interval_seconds": 60,
    }
    payload.update(overrides)
    response = client.post("/api/mail/senders", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


ROUTE = {
    "name": "Ferreterías Colombia",
    "enabled": True,
    "sector": "ferreterias",
    "countries": ["CO"],
    "levels": ["A", "B", "C", "SIN"],
    "physical_address": "Parze SAS · Cra 7 # 71-21, Bogotá, Colombia",
    "steps": [
        {
            "key": "p1",
            "name": "Presentación",
            "subject": "Vende en línea, {{sitio}}",
            "body": "Hola, vimos {{sitio}} en {{pais}}.\n\n¿Te interesa vender en línea?",
            "buttons": [
                {"key": "si", "label": "Sí, quiero saber más", "outcome": "interested", "next": "p2", "thanks": "¡Te escribimos pronto!"},
                {"key": "no", "label": "No me interesa", "outcome": "not_interested", "next": None, "thanks": "Entendido."},
            ],
            "wait_days": 3,
            "no_action_next": "p3",
        },
        {"key": "p2", "name": "Información", "subject": "Así funciona Parze", "body": "Te cuento cómo funciona.", "buttons": [], "wait_days": 0},
        {"key": "p3", "name": "Recordatorio", "subject": "¿Lo viste?", "body": "Solo un recordatorio.", "buttons": [], "wait_days": 0},
    ],
}


def _route(client, **overrides) -> dict:
    payload = {**ROUTE, **overrides}
    response = client.post("/api/mail/routes", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


def _contacts(rows: list[dict]) -> None:
    with SessionLocal() as db:
        for row in rows:
            db.add(Contact(service_origin="test", **row))
        db.commit()


def _seed_ferreterias() -> None:
    _contacts(
        [
            {"email": "c-viejo@ferre.co", "source_url": "https://ferre.co", "country": "CO", "sector": "ferreterias", "prospect_level": "C"},
            {"email": "sin-nivel@ferre2.co", "source_url": "https://ferre2.co", "country": "CO", "sector": "ferreterias", "prospect_level": None},
            {"email": "b@martillo.com.co", "source_url": "https://martillo.com.co", "country": "CO", "sector": "ferreterias", "prospect_level": "B"},
            {"email": "a-nuevo@tornillo.co", "source_url": "https://tornillo.co", "country": "CO", "sector": "ferreterias", "prospect_level": "A"},
            {"email": "a-nuevo@tornillo.co", "phone": "+573001112233", "source_url": "https://tornillo.co/otra", "country": "CO", "sector": "ferreterias", "prospect_level": "A"},
            {"email": "otro@panaderia.co", "source_url": "https://pan.co", "country": "CO", "sector": "panaderias", "prospect_level": "A"},
            {"email": "mx@ferre.mx", "source_url": "https://ferre.mx", "country": "MX", "sector": "ferreterias", "prospect_level": "A"},
            {"email": "cliente@ferre3.co", "source_url": "https://ferre3.co", "country": "CO", "sector": "ferreterias", "prospect_level": "cliente"},
        ]
    )


def _enable(client) -> None:
    assert client.put("/api/mail/status", json={"enabled": True}).status_code == 200


def _button_url(message, label: str) -> str:
    text = message.get_body(("plain",)).get_content()
    match = re.search(re.escape(label) + r": (\S+)", text)
    assert match, text
    return urlparse(match.group(1)).path


def _enrollment(email: str) -> MailEnrollment:
    with SessionLocal() as db:
        return db.scalars(select(MailEnrollment).where(MailEnrollment.email == email)).one()


def test_tokens_and_sealing_roundtrip():
    token = make_button_token(42, "p1", "si")
    assert read_button_token(token) == (42, "p1", "si")
    assert read_button_token(token[:-2] + "xx") is None
    sealed = seal("clave-smtp")
    assert sealed != "clave-smtp" and unseal(sealed) == "clave-smtp"
    assert unseal(sealed[:-4] + "AAAA") is None


def test_route_validation(client):
    bad_loop = {**ROUTE, "steps": [
        {"key": "a", "subject": "x", "body": "x", "no_action_next": "b"},
        {"key": "b", "subject": "x", "body": "x", "no_action_next": "a"},
    ]}
    response = client.post("/api/mail/routes", json=bad_loop)
    assert response.status_code == 422 and "bucle" in response.text
    missing = {**ROUTE, "steps": [{"key": "a", "subject": "x", "body": "x", "buttons": [{"key": "s", "label": "Sí", "next": "zz"}]}]}
    assert client.post("/api/mail/routes", json=missing).status_code == 422
    no_address = {**ROUTE, "physical_address": ""}
    response = client.post("/api/mail/routes", json=no_address)
    assert response.status_code == 422 and "dirección física" in response.text
    # Desactivada se puede guardar como borrador
    assert client.post("/api/mail/routes", json={**no_address, "enabled": False}).status_code == 201


def test_password_is_never_returned(client):
    sender = _sender(client, smtp_username="ventas@envios.parze.co", smtp_password="secreta")
    assert sender["has_password"] is True
    assert "smtp_password" not in sender
    with SessionLocal() as db:
        stored = db.get(MailSender, sender["id"]).smtp_password
    assert stored and "secreta" not in stored
    # Guardar sin contraseña conserva la anterior
    payload = {k: sender[k] for k in ("name", "from_email", "from_name", "smtp_host", "smtp_port", "smtp_security", "smtp_username", "daily_limit", "interval_seconds", "enabled")}
    again = client.put(f"/api/mail/senders/{sender['id']}", json=payload).json()
    assert again["has_password"] is True


def test_nothing_is_sent_until_enabled_and_configured(client, outbox):
    _seed_ferreterias()
    _sender(client)
    _route(client)
    assert engine.run_once(MONDAY_10_BOGOTA)["skipped_reason"] == "disabled"
    _enable(client)
    object.__setattr__(settings, "public_base_url", "")
    status = client.get("/api/mail/status").json()
    assert any(p["code"] == "no_public_url" for p in status["problems"])
    assert engine.run_once(MONDAY_10_BOGOTA)["skipped_reason"] == "problems"
    assert outbox == []


def test_order_levels_then_age_and_one_route_per_email(client, outbox):
    _seed_ferreterias()
    _sender(client, interval_seconds=60)
    _route(client)
    _enable(client)
    with optout_session() as odb, SessionLocal() as db:
        register_exclusion(odb, db, email="b@martillo.com.co", reason="pidió no recibir", actor=Actor.system("prueba"), capture_request=False)
        odb.commit()
        db.commit()
    with SessionLocal() as db:  # la baja ya marca el contacto; se simula uno que llegó sin marcar
        for contact in db.scalars(select(Contact).where(Contact.email == "b@martillo.com.co")):
            contact.suppressed_at = None
        db.commit()

    now = MONDAY_10_BOGOTA
    recipients = []
    for _ in range(6):
        engine.run_once(now)
        now += timedelta(seconds=61)
    recipients = [m["To"] for m in outbox]
    # A primero, luego C (B está excluido), luego sin nivel; ni otro sector, ni MX, ni «cliente»
    assert recipients == ["a-nuevo@tornillo.co", "c-viejo@ferre.co", "sin-nivel@ferre2.co"]
    assert _enrollment("b@martillo.com.co").status == engine.SKIPPED
    first = outbox[0]
    assert first["Subject"] == "Vende en línea, tornillo.co"
    assert first["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    assert "Cra 7 # 71-21" in first.get_body(("plain",)).get_content()
    assert "vimos tornillo.co en Colombia" in first.get_body(("plain",)).get_content()


def test_interval_and_daily_limit(client, outbox):
    _seed_ferreterias()
    _sender(client, interval_seconds=600, daily_limit=2)
    _route(client)
    _enable(client)
    engine.run_once(MONDAY_10_BOGOTA)
    engine.run_once(MONDAY_10_BOGOTA + timedelta(seconds=30))  # dentro de la pausa
    assert len(outbox) == 1
    engine.run_once(MONDAY_10_BOGOTA + timedelta(minutes=11))
    engine.run_once(MONDAY_10_BOGOTA + timedelta(minutes=22))  # límite diario alcanzado
    assert len(outbox) == 2


def test_send_window_respects_weekends(client, outbox):
    _seed_ferreterias()
    _sender(client)
    _route(client)
    _enable(client)
    engine.run_once(SATURDAY_10_BOGOTA)
    assert outbox == []


def test_button_branch_and_no_action_branch(client, outbox):
    _contacts([
        {"email": "uno@ferre.co", "source_url": "https://ferre.co", "country": "CO", "sector": "ferreterias", "prospect_level": "A"},
        {"email": "dos@ferre2.co", "source_url": "https://ferre2.co", "country": "CO", "sector": "ferreterias", "prospect_level": "B"},
    ])
    _sender(client, interval_seconds=60)
    route = _route(client)
    _enable(client)
    now = MONDAY_10_BOGOTA
    engine.run_once(now)
    now += timedelta(minutes=2)
    engine.run_once(now)
    assert [m["To"] for m in outbox] == ["uno@ferre.co", "dos@ferre2.co"]
    assert _enrollment("uno@ferre.co").status == "waiting"

    # El GET (lo que abren los antivirus) no cuenta; el POST sí
    path = _button_url(outbox[0], "Sí, quiero saber más")
    page = client.get(path)
    assert page.status_code == 200 and "Confirma tu respuesta" in page.text
    assert _enrollment("uno@ferre.co").outcome is None
    confirm = client.post(path)
    assert confirm.status_code == 200 and "¡Te escribimos pronto!" in confirm.text
    clicked = _enrollment("uno@ferre.co")
    assert (clicked.status, clicked.step_key, clicked.outcome) == ("active", "p2", "interested")
    client.post(path)  # un segundo clic no repite nada
    with SessionLocal() as db:
        assert db.scalar(select(MailEvent.id).where(MailEvent.kind == "click").offset(1).limit(1)) is None

    now += timedelta(minutes=2)
    engine.run_once(now)  # el seguimiento va antes que contactos nuevos
    assert outbox[-1]["To"] == "uno@ferre.co" and outbox[-1]["Subject"] == "Así funciona Parze"
    assert _enrollment("uno@ferre.co").status == "finished"

    # «dos» no hizo clic: a los 3 días recibe el recordatorio (p3) y termina
    now += timedelta(days=3, minutes=1)
    engine.run_once(now)
    assert _enrollment("dos@ferre2.co").step_key == "p3"
    engine.run_once(now + timedelta(minutes=2))
    assert outbox[-1]["To"] == "dos@ferre2.co" and outbox[-1]["Subject"] == "¿Lo viste?"
    assert _enrollment("dos@ferre2.co").status == "finished"

    stats = client.get(f"/api/mail/routes/{route['id']}/stats").json()
    p1 = next(s for s in stats["steps"] if s["key"] == "p1")
    assert p1["sent"] == 2 and p1["no_action"] == 1
    assert p1["clicks"] == [{"label": "Sí, quiero saber más (interesado)", "count": 1}]
    interesados = client.get("/api/mail/enrollments", params={"outcome": "interested"}).json()
    assert [i["email"] for i in interesados["items"]] == ["uno@ferre.co"]
    csv_text = client.get("/api/mail/enrollments/export", params={"outcome": "interested"}).text
    assert "uno@ferre.co" in csv_text and "dos@ferre2.co" not in csv_text


def test_unsubscribe_link_stops_route(client, outbox):
    _contacts([{"email": "baja@ferre.co", "source_url": "https://ferre.co", "country": "CO", "sector": "ferreterias", "prospect_level": "A"}])
    _sender(client)
    _route(client)
    _enable(client)
    engine.run_once(MONDAY_10_BOGOTA)
    unsubscribe = outbox[0]["List-Unsubscribe"].strip("<>")
    parsed = urlparse(unsubscribe)
    response = client.post(f"{parsed.path}?{parsed.query}")
    assert response.status_code == 200
    assert _enrollment("baja@ferre.co").status == "unsubscribed"
    engine.run_once(MONDAY_10_BOGOTA + timedelta(days=4))
    assert len(outbox) == 1


def test_bounce_and_sender_pause(client, outbox, monkeypatch):
    _contacts([
        {"email": f"c{i}@ferre{i}.co", "source_url": f"https://ferre{i}.co", "country": "CO", "sector": "ferreterias", "prospect_level": "A"}
        for i in range(5)
    ])
    sender = _sender(client, interval_seconds=60)
    _route(client)
    _enable(client)

    def bounce(config, message):
        raise smtp.RecipientRejected("550 5.1.1 User unknown")

    monkeypatch.setattr(engine, "transport", bounce)
    engine.run_once(MONDAY_10_BOGOTA)
    assert _enrollment("c0@ferre0.co").status == "bounced"

    def broken(config, message):
        raise smtp.SenderFailure("535 Authentication failed")

    monkeypatch.setattr(engine, "transport", broken)
    now = MONDAY_10_BOGOTA
    for _ in range(3):
        now += timedelta(minutes=2)
        engine.run_once(now)
    with SessionLocal() as db:
        paused = db.get(MailSender, sender["id"])
        assert paused.consecutive_failures == 3 and paused.paused_until is not None
    # El contacto del fallo no se pierde: sigue activo para reintentar
    assert _enrollment("c1@ferre1.co").status == "active"
    status = client.get("/api/mail/status").json()
    assert any(p["code"] == "sender_paused" for p in status["problems"])


def test_preview_and_test_send(client, outbox):
    _seed_ferreterias()
    sender = _sender(client)
    route = _route(client)
    preview = client.post(f"/api/mail/routes/{route['id']}/preview", json={}).json()
    assert preview["subject"] == "Vende en línea, tornillo.co"
    assert "Sí, quiero saber más" in preview["html"]
    response = client.post(f"/api/mail/routes/{route['id']}/test", json={"to": "gabriel@parze.co", "sender_id": sender["id"]})
    assert response.status_code == 200, response.text
    assert outbox[-1]["Subject"].startswith("[PRUEBA]")
    # Los botones de prueba no registran nada
    path = _button_url(outbox[-1], "Sí, quiero saber más")
    assert "Correo de prueba" in client.post(path).text
    with SessionLocal() as db:
        assert db.scalar(select(MailEnrollment.id).limit(1)) is None


def test_manual_mark_stops_route(client, outbox):
    _contacts([{"email": "respondio@ferre.co", "source_url": "https://ferre.co", "country": "CO", "sector": "ferreterias", "prospect_level": "A"}])
    _sender(client)
    _route(client)
    _enable(client)
    engine.run_once(MONDAY_10_BOGOTA)
    enrollment = _enrollment("respondio@ferre.co")
    response = client.post(f"/api/mail/enrollments/{enrollment.id}/mark", json={"outcome": "interested"})
    assert response.json() == {"ok": True, "status": "finished", "outcome": "interested"}


def test_preview_of_unsaved_step(client, outbox):
    step = ROUTE["steps"][0]
    response = client.post("/api/mail/preview", json={"step": step, "physical_address": "Calle 1"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["subject"] == "Vende en línea, ferreteriaejemplo.com.co"
    assert "Calle 1" in body["text"]
