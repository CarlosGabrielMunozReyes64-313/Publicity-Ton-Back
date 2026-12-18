"""Chats: enlaces con código en los correos, webhooks verificados de WhatsApp y Telegram, vínculo con
la ruta de correo, bajas, aceptación y reglas para escribir (24 h, aceptación, horario Ley 2300)."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.chat import channels, codes, service
from app.chat.models import ChatContact, ChatMessage
from app.config import settings
from app.core.optout import is_email_excluded
from app.database import SessionLocal
from app.mail import engine
from app.mail.models import MailEvent
from tests.test_mail import MONDAY_10_BOGOTA, _contacts, _enable, _enrollment, _route, _sender, outbox  # noqa: F401

SECRET = "app-secret-de-prueba"
TUESDAY_10_BOGOTA = datetime(2030, 1, 8, 15, 0, tzinfo=timezone.utc)
SUNDAY_10_BOGOTA = datetime(2030, 1, 13, 15, 0, tzinfo=timezone.utc)


@pytest.fixture()
def chat_config():
    values = {
        "whatsapp_number": "573154797031",
        "whatsapp_token": "token",
        "whatsapp_phone_number_id": "1234",
        "whatsapp_app_secret": SECRET,
        "whatsapp_verify_token": "verificame",
        "telegram_bot_token": "123:ABC",
        "telegram_bot_username": "ParzeBot",
    }
    old = {k: getattr(settings, k) for k in values}
    for key, value in values.items():
        object.__setattr__(settings, key, value)
    yield
    for key, value in old.items():
        object.__setattr__(settings, key, value)


@pytest.fixture()
def sent_chats(monkeypatch):
    sent: list[tuple] = []
    monkeypatch.setitem(channels.transport, "whatsapp_text", lambda to, text: sent.append(("wa", to, text)) or f"wamid.{len(sent)}")
    monkeypatch.setitem(channels.transport, "whatsapp_template", lambda to, name, lang: sent.append(("wa-tpl", to, name)) or "wamid.t")
    monkeypatch.setitem(channels.transport, "telegram_text", lambda chat, text: sent.append(("tg", chat, text)) or "77")
    return sent


def _wa_payload(sender: str, text: str, message_id: str, name: str = "Ferretería") -> dict:
    return {
        "object": "whatsapp_business_account",
        "entry": [{"changes": [{"field": "messages", "value": {
            "contacts": [{"wa_id": sender, "profile": {"name": name}}],
            "messages": [{"from": sender, "id": message_id, "type": "text", "text": {"body": text}}],
        }}]}],
    }


def _post_wa(client, payload: dict, secret: str = SECRET):
    body = json.dumps(payload).encode()
    signature = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return client.post("/api/chat/whatsapp/webhook", content=body,
                       headers={"Content-Type": "application/json", "X-Hub-Signature-256": signature})


def _post_tg(client, chat_id: int, text: str, message_id: int, secret: str | None = None):
    update = {"update_id": message_id, "message": {"message_id": message_id, "text": text,
              "chat": {"id": chat_id, "type": "private"}, "from": {"id": chat_id, "is_bot": False, "first_name": "Ana", "username": "ana"}}}
    return client.post("/api/chat/telegram/webhook", json=update,
                       headers={"X-Telegram-Bot-Api-Secret-Token": secret or channels.telegram_secret()})


def _chat(channel: str, external_id: str) -> ChatContact:
    with SessionLocal() as db:
        return db.scalars(select(ChatContact).where(ChatContact.channel == channel, ChatContact.external_id == external_id)).one()


def _send_first_email(client, outbox) -> tuple[str, str]:  # noqa: F811
    _contacts([{"email": "info@ferre.co", "phone": "+573001112233", "source_url": "https://ferre.co",
                "country": "CO", "sector": "ferreterias", "prospect_level": "A"}])
    _sender(client)
    _route(client)
    _enable(client)
    engine.run_once(MONDAY_10_BOGOTA)
    assert len(outbox) == 1
    text = outbox[0].get_body(("plain",)).get_content()
    code = codes.make_ref(_enrollment("info@ferre.co").id)
    return text, code


# --------------------------------------------------------------------------- #
def test_codes_roundtrip_and_tamper():
    code = codes.make_ref(12345)
    assert codes.find_ref(f"Hola, vengo del correo (código {code.lower()})") == (12345, code)
    forged = code[:-1] + ("A" if code[-1] != "A" else "B")
    assert codes.find_ref(forged) is None
    assert codes.find_ref("sin código") is None


def test_email_has_chat_links_with_code(client, outbox, chat_config):
    text, code = _send_first_email(client, outbox)
    assert f"https://wa.me/573154797031?text=" in text and code in text.replace("%20", " ")
    assert f"https://t.me/ParzeBot?start={code}" in text
    html = outbox[0].get_body(("html",)).get_content()
    assert "¿Prefieres escribirnos por chat?" in html


def test_no_chat_links_when_route_disables_them(client, outbox, chat_config):
    _contacts([{"email": "info@ferre.co", "source_url": "https://ferre.co", "country": "CO", "sector": "ferreterias", "prospect_level": "A"}])
    _sender(client)
    _route(client, chat_links=False)
    _enable(client)
    engine.run_once(MONDAY_10_BOGOTA)
    assert "wa.me" not in outbox[0].get_body(("plain",)).get_content()


def test_whatsapp_webhook_verification(client, chat_config):
    ok = client.get("/api/chat/whatsapp/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "verificame", "hub.challenge": "42"})
    assert ok.status_code == 200 and ok.text == "42"
    bad = client.get("/api/chat/whatsapp/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "otro", "hub.challenge": "42"})
    assert bad.status_code == 403
    assert _post_wa(client, _wa_payload("573009998877", "hola", "wamid.x"), secret="falso").status_code == 401


def test_whatsapp_message_with_code_stops_route(client, outbox, chat_config, sent_chats):
    _text, code = _send_first_email(client, outbox)
    response = _post_wa(client, _wa_payload("573215550000", f"Hola Parze, quiero saber más (código {code})", "wamid.1"))
    assert response.status_code == 200
    enrollment = _enrollment("info@ferre.co")
    assert (enrollment.status, enrollment.outcome) == ("finished", "interested")
    chat = _chat("whatsapp", "573215550000")
    assert chat.email == "info@ferre.co" and chat.linked_by == "code" and chat.phone == "+573215550000"
    assert sent_chats and sent_chats[0][0] == "wa" and "Responde SÍ" in sent_chats[0][2]  # bienvenida automática
    with SessionLocal() as db:
        assert db.scalars(select(MailEvent).where(MailEvent.kind == "chat")).first() is not None

    # Mismo mensaje reenviado por Meta: no se duplica
    _post_wa(client, _wa_payload("573215550000", f"Hola Parze, quiero saber más (código {code})", "wamid.1"))
    with SessionLocal() as db:
        assert len(db.scalars(select(ChatMessage).where(ChatMessage.direction == "in")).all()) == 1

    # «SÍ» → aceptó más mensajes
    _post_wa(client, _wa_payload("573215550000", "Sí", "wamid.2"))
    assert _chat("whatsapp", "573215550000").opted_in_at is not None


def test_whatsapp_link_by_phone_and_optout(client, outbox, chat_config, sent_chats):
    _send_first_email(client, outbox)
    _post_wa(client, _wa_payload("573001112233", "Buenas, ¿cuánto cuesta?", "wamid.10"))
    chat = _chat("whatsapp", "573001112233")
    assert chat.linked_by == "phone" and chat.email == "info@ferre.co"

    _post_wa(client, _wa_payload("573001112233", "BAJA", "wamid.11"))
    chat = _chat("whatsapp", "573001112233")
    assert chat.opted_out_at is not None and chat.opted_in_at is None
    assert is_email_excluded("info@ferre.co")
    assert _enrollment("info@ferre.co").status == "unsubscribed"
    assert any("no te enviaremos más mensajes" in s[2] for s in sent_chats)

    # Después de la baja no se le puede escribir, ni a mano
    response = client.post(f"/api/chat/contacts/{chat.id}/send", json={"text": "¿Seguro?"})
    assert response.status_code == 409


def test_send_rules_window_optin_and_legal_hours(client, chat_config, sent_chats):
    with SessionLocal() as db:
        replies = service.handle_inbound(db, channel="whatsapp", external_id="573110000000", text="hola",
                                         message_id="m1", phone="+573110000000", now=MONDAY_10_BOGOTA)
        assert len(replies) == 1  # bienvenida
        contact = db.scalars(select(ChatContact)).one()
        # Dentro de las 24 h: texto libre
        assert service.send(db, contact, text="Te cuento…", now=MONDAY_10_BOGOTA + timedelta(hours=2)).status == "sent"
        later = TUESDAY_10_BOGOTA + timedelta(days=1)
        # Fuera de las 24 h y sin aceptación: no
        with pytest.raises(service.SendRefused):
            service.send(db, contact, template_name="seguimiento", now=later)
        contact.opted_in_at = MONDAY_10_BOGOTA
        db.commit()
        # Con aceptación: WhatsApp exige plantilla…
        with pytest.raises(service.SendRefused):
            service.send(db, contact, text="Hola de nuevo", now=later)
        # …y el horario de la Ley 2300
        with pytest.raises(service.SendRefused):
            service.send(db, contact, template_name="seguimiento", now=SUNDAY_10_BOGOTA)
        assert service.send(db, contact, template_name="seguimiento", now=later).status == "sent"
    assert [s[0] for s in sent_chats] == ["wa", "wa-tpl"]


def test_telegram_start_with_code(client, outbox, chat_config, sent_chats):
    _text, code = _send_first_email(client, outbox)
    assert _post_tg(client, 555, f"/start {code}", 1, secret="malo").status_code == 401
    assert _post_tg(client, 555, f"/start {code}", 1).status_code == 200
    chat = _chat("telegram", "555")
    assert chat.email == "info@ferre.co" and chat.username == "ana"
    assert _enrollment("info@ferre.co").outcome == "interested"
    assert sent_chats[0][:2] == ("tg", "555")

    listing = client.get("/api/chat/contacts").json()
    assert listing["total"] == 1 and listing["items"][0]["can_write"] is True
    convo = client.get(f"/api/chat/contacts/{chat.id}/messages").json()
    assert [m["direction"] for m in convo["messages"]] == ["in", "out"]
    reply = client.post(f"/api/chat/contacts/{chat.id}/send", json={"text": "¡Hola Ana!"})
    assert reply.status_code == 200 and sent_chats[-1] == ("tg", "555", "¡Hola Ana!")


def test_status_and_settings(client, chat_config):
    status = client.get("/api/chat/status").json()
    assert status["whatsapp"]["api"] and status["whatsapp"]["signature"] and status["telegram"]["links"]
    assert status["whatsapp"]["sample_link"].startswith("https://wa.me/573154797031")
    assert status["settings"]["welcome_text_en"].startswith("Hi! Thanks for reaching out to")
    assert "Hi%20" in status["whatsapp"]["sample_link_en"] and "know%20more" in status["whatsapp"]["sample_link_en"]
    saved = client.put("/api/chat/settings", json={"auto_reply": False, "welcome_text": "Hola"}).json()
    assert saved["welcome_text"] == "Hola" and saved["auto_reply"] is False
    assert saved["welcome_text_en"].startswith("Hi!")  # sin welcome_text_en no se toca
    saved = client.put("/api/chat/settings", json={"auto_reply": True, "welcome_text": "Hola", "welcome_text_en": "Hello"}).json()
    assert saved["welcome_text_en"] == "Hello"


def test_whatsapp_webhook_requires_app_secret(client):
    response = client.post("/api/chat/whatsapp/webhook", json={})
    assert response.status_code == 503


# --------------------------------------------------------------------------- #
# Botón con enlace (página o calendario propio) y marca de la campaña
# --------------------------------------------------------------------------- #
def _link_route(client) -> None:
    from tests.test_mail import ROUTE

    steps = [dict(step) for step in ROUTE["steps"]]
    steps[0] = {**steps[0], "buttons": [
        {"key": "cita", "label": "Agendar una cita", "outcome": "interested", "next": None,
         "url": "https://cal.com/cns/demo?tipo=ferreteria"},
        {"key": "no", "label": "No me interesa", "outcome": "not_interested", "next": None},
    ]}
    _route(client, steps=steps)


def test_link_button_registers_click_and_redirects(client, outbox):
    from tests.test_mail import _button_url

    _contacts([{"email": "info@ferre.co", "source_url": "https://ferre.co", "country": "CO", "sector": "ferreterias", "prospect_level": "A"}])
    _sender(client)
    _link_route(client)
    _enable(client)
    engine.run_once(MONDAY_10_BOGOTA)
    path = _button_url(outbox[0], "Agendar una cita")

    page = client.get(path)
    assert page.status_code == 200 and "cal.com" in page.text
    assert "form-action 'self' https://cal.com" in page.headers["content-security-policy"]
    assert _enrollment("info@ferre.co").outcome is None  # abrir el enlace no cuenta

    done = client.post(path, follow_redirects=False)
    assert done.status_code == 303
    location = done.headers["location"]
    enrollment = _enrollment("info@ferre.co")
    assert location.startswith("https://cal.com/cns/demo?tipo=ferreteria&ref=")
    assert codes.make_ref(enrollment.id) in location and "utm_source=email" in location and f"utm_campaign=ruta-{enrollment.route_id}" in location
    assert (enrollment.status, enrollment.outcome) == ("finished", "interested")


def test_link_button_rejects_bad_url(client):
    from tests.test_mail import ROUTE

    steps = [dict(step) for step in ROUTE["steps"]]
    steps[0] = {**steps[0], "buttons": [{"key": "x", "label": "Ver", "outcome": "other", "next": None, "url": "javascript:alert(1)"}]}
    response = client.post("/api/mail/routes", json={**ROUTE, "steps": steps})
    assert response.status_code == 422


def test_brand_in_whatsapp_text_and_welcome(client, chat_config):
    assert "Hola%20CNS" in codes.whatsapp_link("PZ-1-ABCD")
    with SessionLocal() as db:
        from app.chat.models import LEGACY_WELCOMES, ChatSettings

        db.add(ChatSettings(id=1, auto_reply=True, welcome_text=LEGACY_WELCOMES[0]))
        db.commit()
        row = service.get_settings_row(db)
        assert "escribir a CNS" in row.welcome_text and "Parze" not in row.welcome_text
    assert client.get("/api/mail/status").json()["brand"] == "CNS"
