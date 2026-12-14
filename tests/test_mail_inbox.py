"""Lector de la bandeja: respuestas, bajas pedidas por correo, autorrespuestas, rebotes,
freno por rebotes y validación MX."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import func, select

from app.config import settings
from app.core.optout import is_email_excluded
from app.database import SessionLocal
from app.mail import engine, inbox, replies
from app.mail.models import MailEvent, MailSender
from tests.test_mail import MONDAY_10_BOGOTA, _contacts, _enable, _enrollment, _route, outbox  # noqa: F401

SENDER = {
    "name": "Laura",
    "from_email": "laura@parze.co",
    "from_name": "Laura de Parze",
    "smtp_host": "smtp.gmail.com",
    "smtp_port": 587,
    "smtp_security": "starttls",
    "smtp_username": "laura@parze.co",
    "smtp_password": "clave-de-aplicacion",
    "daily_limit": 50,
    "interval_seconds": 60,
}


class FakeImap:
    """Servidor IMAP de mentira: guarda los correos por UID."""

    def __init__(self, messages: dict[int, bytes] | None = None, validity: int = 1) -> None:
        self.messages = dict(messages or {})
        self.validity = validity
        self.readonly: list[bool] = []

    def select(self, folder, readonly=False):
        self.readonly.append(readonly)
        return "OK", [str(len(self.messages)).encode()]

    def response(self, code):
        return code, [str(self.validity).encode()]

    def uid(self, command, *args):
        if command == "SEARCH":
            criteria = args[1:]
            if criteria[0] == "UID":
                start = int(criteria[1].split(":")[0])
                found = [u for u in self.messages if u >= start] or ([max(self.messages)] if self.messages else [])
            else:
                found = list(self.messages)
            return "OK", [" ".join(str(u) for u in sorted(found)).encode()]
        if command == "FETCH":
            uid = int(args[0])
            raw = self.messages[uid]
            return "OK", [(f"1 (UID {uid} BODY[]<0> {{{len(raw)}}}".encode(), raw), b")"]
        raise AssertionError(command)

    def logout(self):
        return "BYE", []


@pytest.fixture()
def fake_imap(monkeypatch):
    server = FakeImap()
    monkeypatch.setattr(inbox, "connect", lambda config: server)
    return server


def _sender(client, **overrides) -> dict:
    response = client.post("/api/mail/senders", json={**SENDER, **overrides})
    assert response.status_code == 201, response.text
    return response.json()


def _mail(headers: dict[str, str], body: str) -> bytes:
    lines = [f"{k}: {v}" for k, v in headers.items()]
    lines += ["MIME-Version: 1.0", "Content-Type: text/plain; charset=UTF-8", "Content-Transfer-Encoding: 8bit", "", body]
    return "\r\n".join(lines).encode()


def _dsn(recipient: str) -> bytes:
    return (
        "From: Mail Delivery Subsystem <mailer-daemon@googlemail.com>\r\n"
        "To: laura@parze.co\r\n"
        "Subject: Delivery Status Notification (Failure)\r\n"
        "Message-ID: <dsn-1@googlemail.com>\r\n"
        "Auto-Submitted: auto-replied\r\n"
        "MIME-Version: 1.0\r\n"
        'Content-Type: multipart/report; boundary="BB"; report-type=delivery-status\r\n\r\n'
        "--BB\r\nContent-Type: text/plain\r\n\r\nAddress not found.\r\n\r\n"
        "--BB\r\nContent-Type: message/delivery-status\r\n\r\n"
        "Reporting-MTA: dns; googlemail.com\r\n\r\n"
        f"Final-Recipient: rfc822; {recipient}\r\nAction: failed\r\nStatus: 5.1.1\r\n\r\n"
        "--BB--\r\n"
    ).encode()


def _events(kind: str) -> list[MailEvent]:
    with SessionLocal() as db:
        return list(db.scalars(select(MailEvent).where(MailEvent.kind == kind).order_by(MailEvent.id)))


# --------------------------------------------------------------------------- #
# Lectura y clasificación (sin base de datos)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("text", "intent"),
    [
        ("Por favor denme de baja de su lista", "unsubscribe"),
        ("No me vuelvan a escribir", "unsubscribe"),
        ("Please remove me from your list", "unsubscribe"),
        ("No autorizo el tratamiento de mis datos", "unsubscribe"),
        ("No nos interesa por ahora, gracias.", "not_interested"),
        ("Ya tenemos tienda en línea", "not_interested"),
        ("Me interesa, ¿cuánto cuesta?", "interested"),
        ("Sí, llámenme mañana en la tarde", "interested"),
        ("Gracias, lo reviso con mi socio", "other"),
        ("", "other"),
    ],
)
def test_classify(text, intent):
    assert replies.classify(text) == intent


def test_quoted_original_is_ignored():
    gmail = (
        "Gracias, lo reviso con mi socio.\n\n"
        "El lun, 14 dic 2026 a las 10:00, Laura de Parze (<\nlaura@parze.co>) escribió:\n\n"
        "> Sí, quiero saber más: https://x\n> No me interesa: https://y\n"
    )
    assert replies.strip_quoted(gmail) == "Gracias, lo reviso con mi socio."
    outlook = (
        "Me interesa\n\n________________________________\n"
        "De: Laura de Parze <laura@parze.co>\nEnviado: lunes, 14 de diciembre de 2026\n"
        "Para: info@ferre.co\nAsunto: Pedidos en línea\n\nNo me interesa: https://y\n"
    )
    assert replies.classify(replies.strip_quoted(outlook)) == "interested"


def test_parse_bounce_and_auto_reply():
    bounce = replies.parse(_dsn("info@no-existe.co"))
    assert bounce.bounce and bounce.failed_recipients == ["info@no-existe.co"]
    auto = replies.parse(_mail({"From": "info@ferre.co", "Subject": "Respuesta automática: Fuera de la oficina",
                                "Auto-Submitted": "auto-replied"}, "Vuelvo el lunes"))
    assert auto.automatic and not auto.bounce


# --------------------------------------------------------------------------- #
# De la bandeja a las rutas
# --------------------------------------------------------------------------- #
def test_replies_stop_route_and_no_reply_gets_followup(client, outbox, fake_imap):
    emails = ["a@ferre-a.co", "b@ferre-b.co", "c@ferre-c.co", "d@ferre-d.co", "e@ferre-e.co"]
    _contacts([
        {"email": e, "source_url": f"https://{e.split('@')[1]}", "country": "CO", "sector": "ferreterias", "prospect_level": "A"}
        for e in emails
    ])
    sender = _sender(client)
    _route(client)
    _enable(client)
    now = MONDAY_10_BOGOTA
    for _ in emails:
        engine.run_once(now)
        now += timedelta(minutes=2)
    assert len(outbox) == 5
    message_ids = {str(m["To"]): str(m["Message-ID"]) for m in outbox}

    fake_imap.messages = {
        # Contesta otra persona de la empresa, citando el correo con sus botones
        10: _mail(
            {"From": "Gerente <gerente@ferre-a.co>", "Subject": "Re: Vende en línea", "Message-ID": "<r10@mail.co>",
             "In-Reply-To": message_ids["a@ferre-a.co"]},
            "No nos interesa, gracias.\n\nEl lun, 14 dic 2026, Laura escribió:\n> Sí, quiero saber más: https://x",
        ),
        11: _mail({"From": "b@ferre-b.co", "Subject": "Precios", "Message-ID": "<r11@mail.co>"}, "Me interesa, ¿cuánto cuesta?"),
        12: _mail({"From": "c@ferre-c.co", "Subject": "Re: Vende en línea", "Message-ID": "<r12@mail.co>"}, "Por favor no me escriban más."),
        13: _mail({"From": "d@ferre-d.co", "Subject": "Respuesta automática: Fuera de la oficina", "Message-ID": "<r13@mail.co>",
                   "Auto-Submitted": "auto-replied"}, "Vuelvo el lunes."),
        14: _dsn("e@ferre-e.co"),
        15: _mail({"From": "news@otra-empresa.com", "Subject": "Boletín", "Message-ID": "<r15@mail.co>", "List-Id": "<n.otra>"}, "Ofertas"),
        16: _mail({"From": "laura@parze.co", "Subject": "Copia", "Message-ID": "<r16@mail.co>"}, "Mi propio correo"),
    }
    summary = inbox.poll_all(now)
    assert summary["replied"] == 3 and summary["auto"] == 1 and summary["bounced"] == 1 and summary["ignored"] == 2
    assert all(fake_imap.readonly)  # nunca marca nada como leído

    a, b, c, d, e = (_enrollment(x) for x in emails)
    assert (a.status, a.outcome) == ("finished", "not_interested")
    assert (b.status, b.outcome) == ("finished", "interested")
    assert (c.status, c.outcome) == ("unsubscribed", "not_interested")
    assert d.status == "waiting" and d.outcome is None
    assert e.status == "bounced"
    assert is_email_excluded("c@ferre-c.co")
    assert "desde gerente@ferre-a.co" in _events("replied")[0].detail
    with SessionLocal() as db:
        assert db.get(MailSender, sender["id"]).imap_last_uid == 16

    # Pasan los días de espera: solo «d» (sin respuesta de una persona) recibe el siguiente correo
    later = now + timedelta(days=4)
    for _ in range(5):
        engine.run_once(later)
        later += timedelta(minutes=2)
    assert [str(m["To"]) for m in outbox[5:]] == ["d@ferre-d.co"]

    # Si el servidor reinicia la numeración, se releen los correos pero no se duplica nada
    fake_imap.validity = 2
    again = inbox.poll_all(later)
    assert again["replied"] == 0 and again["bounced"] == 0
    assert len(_events("replied")) == 3


def test_inbox_error_is_reported(client, monkeypatch):
    _sender(client)

    def refuse(config):
        raise inbox.InboxError("Usuario o contraseña IMAP rechazados (laura@parze.co)")

    monkeypatch.setattr(inbox, "connect", refuse)
    inbox.poll_all()
    problems = client.get("/api/mail/status").json()["problems"]
    assert any(p["code"] == "inbox_error" for p in problems)
    response = client.post("/api/mail/senders/1/imap-test")
    assert response.status_code == 502


def test_sender_inbox_settings_and_warnings(client, fake_imap):
    created = _sender(client)
    assert created["imap_enabled"] is True
    assert created["imap_host_effective"] == "imap.gmail.com"
    fake_imap.messages = {1: b"x", 2: b"y"}
    result = client.post(f"/api/mail/senders/{created['id']}/imap-test").json()
    assert result == {"ok": True, "host": "imap.gmail.com", "folder": "INBOX", "messages": 2}

    no_password = _sender(client, name="Sin clave", from_email="otro@parze.co", smtp_username="otro@parze.co", smtp_password=None)
    assert client.post(f"/api/mail/senders/{no_password['id']}/imap-test").status_code == 502

    client.put(f"/api/mail/senders/{created['id']}", json={**SENDER, "reply_to": "ventas@parze.co"})
    status = client.get("/api/mail/status").json()
    assert "inbox" in status and status["inbox"]["readers"] == 2
    assert any(p["code"] == "reply_to_elsewhere" for p in status["problems"])

    for sender_id in (created["id"], no_password["id"]):
        client.put(f"/api/mail/senders/{sender_id}", json={**SENDER, "imap_enabled": False})
    assert any(p["code"] == "no_inbox" for p in client.get("/api/mail/status").json()["problems"])


# --------------------------------------------------------------------------- #
# Freno por rebotes y validación MX
# --------------------------------------------------------------------------- #
def test_bounce_rate_pauses_sender(client):
    created = _sender(client)
    now = MONDAY_10_BOGOTA
    with SessionLocal() as db:
        sender = db.get(MailSender, created["id"])
        for i in range(20):
            db.add(MailEvent(kind="sent", sender_id=sender.id, email=f"x{i}@a.co", created_at=now - timedelta(hours=1)))
        db.add(MailEvent(kind="bounced", sender_id=sender.id, email="x0@a.co", created_at=now - timedelta(minutes=30)))
        db.commit()
        assert engine.check_bounce_rate(db, sender, now) is False  # 1 de 20 = 5 %: dentro del tope
        db.add(MailEvent(kind="bounced", sender_id=sender.id, email="x1@a.co", created_at=now - timedelta(minutes=20)))
        db.commit()
        assert engine.check_bounce_rate(db, sender, now) is True  # 2 de 20 = 10 %
        db.commit()
        db.refresh(sender)
        assert sender.paused_until is not None and "rebotes" in sender.last_error
        assert engine.sender_ready(db, sender, now) is False


def test_domains_without_mail_are_skipped(client, outbox, monkeypatch):
    _contacts([
        {"email": "info@sin-correo.co", "source_url": "https://sin-correo.co", "country": "CO", "sector": "ferreterias", "prospect_level": "A"},
        {"email": "info@ferre-ok.co", "source_url": "https://ferre-ok.co", "country": "CO", "sector": "ferreterias", "prospect_level": "A"},
    ])
    _sender(client)
    _route(client)
    _enable(client)
    monkeypatch.setattr(engine, "_mx_lookup", lambda domain: domain != "sin-correo.co")
    engine._MX_CACHE.clear()
    object.__setattr__(settings, "mail_verify_mx", True)
    try:
        engine.run_once(MONDAY_10_BOGOTA)
    finally:
        object.__setattr__(settings, "mail_verify_mx", False)
    assert [str(m["To"]) for m in outbox] == ["info@ferre-ok.co"]
    skipped = _enrollment("info@sin-correo.co")
    assert skipped.status == "bounced" and skipped.sender_id is None
    with SessionLocal() as db:
        counted = db.scalar(select(func.count(MailEvent.id)).where(MailEvent.kind == "bounced", MailEvent.sender_id.is_not(None)))
    assert counted == 0  # no cuenta para el freno del buzón


def test_unknown_dns_does_not_block(monkeypatch):
    monkeypatch.setattr(engine, "_mx_lookup", lambda domain: None)
    engine._MX_CACHE.clear()
    object.__setattr__(settings, "mail_verify_mx", True)
    try:
        assert engine.domain_accepts_mail("cualquiera.co") is True
    finally:
        object.__setattr__(settings, "mail_verify_mx", False)
