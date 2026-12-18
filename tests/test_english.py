"""Rutas en inglés: el pie, las páginas de los enlaces, la baja y el chat salen en inglés."""

from __future__ import annotations

from urllib.parse import urlparse

from app.chat import codes
from app.mail import engine
from tests.test_chat import _chat, _post_tg, _post_wa, _wa_payload, chat_config, sent_chats  # noqa: F401
from tests.test_mail import (  # noqa: F401
    MONDAY_10_BOGOTA,
    ROUTE,
    _button_url,
    _contacts,
    _enable,
    _enrollment,
    _route,
    _sender,
    outbox,
)

EN_STEPS = [
    {
        "key": "p1",
        "name": "Intro",
        "subject": "{{sitio}}: sell online",
        "body": "Hi {{sitio}} team, we saw you in {{pais}} ({{sector}}).",
        "buttons": [
            {"key": "yes", "label": "Tell me more", "outcome": "interested", "next": None, "thanks": "Thanks! We'll be in touch."},
            {"key": "no", "label": "Not interested", "outcome": "not_interested", "next": None, "thanks": ""},
        ],
        "wait_days": 5,
        "no_action_next": None,
    }
]


def _send_english(client, outbox, **overrides):  # noqa: F811
    _contacts([{"email": "info@hardware.com", "phone": "+12125550100", "source_url": "https://hardware.com",
                "country": "US", "sector": "ferreterias", "prospect_level": "A"}])
    _sender(client)
    route = _route(client, name="USA", countries=["US"], language="en", steps=EN_STEPS,
                   physical_address="CNS · Calle 29 #31a-17, Colombia", **overrides)
    assert route["language"] == "en"
    _enable(client)
    engine.run_once(MONDAY_10_BOGOTA)
    assert len(outbox) == 1
    return outbox[0]


def test_english_email_footer_variables_and_chat(client, outbox, chat_config):
    message = _send_english(client, outbox)
    text = message.get_body(("plain",)).get_content()
    html = message.get_body(("html",)).get_content()
    assert "we saw you in United States (Hardware stores)" in text
    assert "If you'd rather not receive more emails:" in text and "&lang=en" in text
    assert "Prefer to chat?" in text and "Hi%20CNS%2C%20I%27d%20like%20to%20know%20more" in text
    assert '<html lang="en">' in html and "Unsubscribe from these emails" in html
    assert "Darme de baja" not in html and "Prefieres" not in html


def test_spanish_route_is_unchanged(client, outbox, chat_config):
    _contacts([{"email": "info@ferre.co", "source_url": "https://ferre.co", "country": "CO", "sector": "ferreterias", "prospect_level": "A"}])
    _sender(client)
    route = _route(client)
    assert route["language"] == "es"
    _enable(client)
    engine.run_once(MONDAY_10_BOGOTA)
    text = outbox[0].get_body(("plain",)).get_content()
    assert "Si no quieres recibir más correos:" in text and "lang=en" not in text
    assert "Hola%20CNS" in text


def test_english_unsubscribe_page(client, outbox):
    message = _send_english(client, outbox)
    text = message.get_body(("plain",)).get_content()
    url = next(line.split(": ", 1)[1] for line in text.splitlines() if line.startswith("If you'd rather"))
    parsed = urlparse(url)
    page = client.get(f"{parsed.path}?{parsed.query}")
    assert page.status_code == 200
    assert '<html lang="en">' in page.text and "Confirm unsubscribe" in page.text and "I&#x27;m not interested" not in page.text
    assert "I'm not interested" in page.text and "lang=en" in page.text
    done = client.post(f"{parsed.path}?{parsed.query}", data={"decline_reason": "NO_INTERESA"})
    assert done.status_code == 200 and "has been added to our exclusion list" in done.text
    assert _enrollment("info@hardware.com").status == "unsubscribed"


def test_english_button_pages(client, outbox, chat_config):
    message = _send_english(client, outbox)
    path = _button_url(message, "Tell me more")
    page = client.get(path)
    assert '<html lang="en">' in page.text and "Confirm your answer" in page.text and "You chose:" in page.text
    done = client.post(path)
    assert "Thank you!" in done.text and "Thanks! We&#x27;ll be in touch." in done.text
    assert "Would you rather talk now?" in done.text and "You can close this page." in done.text

    path_no = _button_url(message, "Not interested")
    page = client.post(path_no)
    assert "Thanks for your answer!" in page.text  # sin texto propio: el de fábrica en inglés


def test_test_pages_are_bilingual(client):
    from app.mail.links import make_button_token

    page = client.get(f"/api/mail/r/{make_button_token(0, 'p1', 'yes')}")
    assert "Correo de prueba" in page.text and "Test email" in page.text


def test_english_preview(client):
    route = _route(client, language="en", steps=EN_STEPS, enabled=False)
    preview = client.post(f"/api/mail/routes/{route['id']}/preview", json={}).json()
    assert "Unsubscribe from these emails" in preview["html"]
    draft = client.post("/api/mail/preview", json={"step": EN_STEPS[0], "language": "en"}).json()
    assert "If you'd rather not receive more emails" in draft["text"]
    draft_es = client.post("/api/mail/preview", json={"step": EN_STEPS[0]}).json()
    assert "Si no quieres recibir más correos" in draft_es["text"]


def test_bad_language_rejected(client):
    response = client.post("/api/mail/routes", json={**ROUTE, "language": "fr"})
    assert response.status_code == 422


def test_chat_from_english_route_gets_english_welcome(client, outbox, chat_config, sent_chats):
    _send_english(client, outbox)
    code = codes.make_ref(_enrollment("info@hardware.com").id)
    assert _post_tg(client, 501, f"/start {code}", 1).status_code == 200
    assert _chat("telegram", "501").language == "en"
    assert sent_chats[-1][2].startswith("Hi! Thanks for reaching out to CNS")
    _post_tg(client, 501, "yes", 2)
    assert sent_chats[-1][2].startswith("Great! We'll message you here")
    _post_tg(client, 501, "STOP", 3)
    assert sent_chats[-1][2].startswith("Done, we won't message you here anymore")


def test_unlinked_chat_language_is_guessed(client, chat_config, sent_chats):
    _post_wa(client, _wa_payload("12125550199", "Hi CNS, I'd like to know more", "wamid.en1"))
    assert _chat("whatsapp", "12125550199").language == "en"
    assert sent_chats[-1][2].startswith("Hi! Thanks for reaching out to CNS")
    _post_wa(client, _wa_payload("573001110000", "Hola, quiero información", "wamid.es1"))
    assert _chat("whatsapp", "573001110000").language == "es"
    assert sent_chats[-1][2].startswith("¡Hola! Gracias por escribir a CNS")
