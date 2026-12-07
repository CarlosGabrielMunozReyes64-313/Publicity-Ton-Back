"""Módulo CRM integrado: lista de supresión en la ingesta y el scraper, rutas /api/crm, auditoría.

Se ejecutan con SQLite por defecto y con PostgreSQL usando TEST_DATABASE_URL (ver conftest).
La prueba de migración desde el antiguo CRM necesita además TEST_CRM_SOURCE_URL (PostgreSQL).
"""

from __future__ import annotations

import csv
import io
import json
import os
import time
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import func, select, text

from app.config import settings
from app.core.extractor import parse_html
from app.core.fetcher import FetchResult, PageFetcher
from app.core.tokens import create_unsubscribe_token, read_unsubscribe_token
from app.crm.signatures import sign_webhook_body, verify_webhook_signature
from app.crm.suppression import SuppressionUnavailable, is_blockable_domain, phone_key
from app.database import SessionLocal, engine, is_postgres, triggers_link_blocks
from app.models import AuditEvent, Contact
from tests.conftest import HEADERS
from tests.test_users_optout import (
    PASSWORD,
    login,
    make_admin,
    make_user,
    register,
    user_id,
)

SECRET = settings.suppression_webhook_secret


# --------------------------------------------------------------------------- #
# Utilidades
# --------------------------------------------------------------------------- #
def ingest(client, contacts, **extra):
    response = client.post(
        "/api/webhook/ingest", json={"service_origin": "n8n", "contacts": contacts, **extra}, headers=HEADERS
    )
    assert response.status_code == 200, response.text
    return response.json()


def audit_actions() -> list[str]:
    with SessionLocal() as db:
        return [event.action for event in db.scalars(select(AuditEvent).order_by(AuditEvent.id))]


def crm_error(response) -> str:
    body = response.json()
    assert "error" in body and "detail" in body, body
    return body["error"]["code"]


def signed(body: dict, *, timestamp: int | None = None) -> tuple[str, dict[str, str]]:
    raw = json.dumps(body)
    return raw, {"X-Signature": sign_webhook_body(raw, SECRET, timestamp), "Content-Type": "application/json"}


# --------------------------------------------------------------------------- #
# Unidades puras
# --------------------------------------------------------------------------- #
def test_helpers():
    assert phone_key("+57 300 123 4567") == phone_key("3001234567") == "3001234567"
    assert phone_key("123") is None
    assert is_blockable_domain("empresa.co") and is_blockable_domain("empresa.wixsite.com")
    assert not is_blockable_domain("gmail.com") and not is_blockable_domain("es-la.facebook.com")
    raw = '{"email":"a@b.co"}'
    header = sign_webhook_body(raw, "s" * 32, timestamp=1_700_000_000)
    assert verify_webhook_signature(raw, header, "s" * 32, now=1_700_000_100)
    assert not verify_webhook_signature(raw, header, "s" * 32, now=1_700_001_000)  # caducada
    assert not verify_webhook_signature(raw + " ", header, "s" * 32, now=1_700_000_100)  # cuerpo alterado
    assert not verify_webhook_signature(raw, "t=abc,v1=00", "s" * 32)


def test_unsubscribe_tokens_expire_and_accept_legacy_format():
    token = create_unsubscribe_token("Lector@Cliente.co", "c1")
    assert read_unsubscribe_token(token) == ("lector@cliente.co", "c1")
    old = create_unsubscribe_token("x@cliente.co", now=int(time.time()) - 400 * 86400)
    assert read_unsubscribe_token(old) is None  # caducó (365 días)
    # Formato anterior del backend (sin "v" ni "exp") sigue siendo válido
    import base64
    import hashlib
    import hmac

    from app.config import get_optout_token_secret

    body = base64.urlsafe_b64encode(json.dumps({"e": "viejo@cliente.co", "c": None, "t": 1}).encode()).rstrip(b"=").decode()
    sig = base64.urlsafe_b64encode(
        hmac.new(get_optout_token_secret(), body.encode(), hashlib.sha256).digest()
    ).rstrip(b"=").decode()
    assert read_unsubscribe_token(f"{body}.{sig}") == ("viejo@cliente.co", None)
    assert read_unsubscribe_token(f"{body}.{sig}x") is None


# --------------------------------------------------------------------------- #
# Ingesta (webhook) respetando la lista de exclusión
# --------------------------------------------------------------------------- #
def test_ingest_blocks_suppressed_email_phone_and_company_domain(client):
    admin = make_admin(client)
    created = client.post(
        "/api/company-contacts",
        json={"company_name": "Empresa Uno SAS", "nit": "900373913-4", "corporate_email": "gerencia@empresauno.co",
              "website": "https://www.empresauno.co"},
        headers=admin,
    )
    assert created.status_code == 201, created.text
    for payload in (
        {"email": "no@cliente.co"},
        {"email": "llamadas@otra.co", "phone": "+57 300 999 8877"},
        {"email": "juridica@empresauno.co", "nit": "900373913"},  # toda la empresa
        {"email": "persona@gmail.com", "nit": "800197268"},  # dominio gratuito: no bloquea gmail.com
    ):
        assert client.post("/api/optout", json=payload, headers=admin).status_code == 201

    contacts = [
        {"email": "No@Cliente.co"},  # correo excluido
        {"phone": "300 999 8877"},  # teléfono excluido (mismos últimos 10 dígitos)
        {"email": "ventas@empresauno.co"},  # dominio de la empresa excluida por NIT
        {"email": "rrhh@sede.empresauno.co"},  # subdominio
        {"email": "ok@libre.co", "phone": "+57 310 000 0001"},
        {"email": "otra.persona@gmail.com"},
    ]
    preview = ingest(client, contacts, dry_run=True)
    assert preview["saved"] == 2 and preview["suppressed"] == 4
    assert preview["suppressed_by_reason"] == {"email": 1, "phone": 1, "company_domain": 2}

    body = ingest(client, contacts)
    assert body["saved"] == 2 and body["suppressed"] == 4 and body["ignored_duplicates"] == 0
    with SessionLocal() as db:
        stored = sorted(e for e in db.scalars(select(Contact.email)) if e)
    assert stored == ["ok@libre.co", "otra.persona@gmail.com"]
    assert "ingest.blocked" in audit_actions()
    crm_logs = client.get("/api/logs", params={"category": "crm"}).json()["items"]
    assert any("bloqueados por la lista de exclusión" in item["message"] for item in crm_logs)


def test_ingest_fails_closed_and_can_be_disabled(client, monkeypatch):
    admin = make_admin(client)
    client.post("/api/optout", json={"email": "baja@cliente.co"}, headers=admin)

    def broken(*_args, **_kwargs):
        raise SuppressionUnavailable("caída simulada")

    monkeypatch.setattr("app.crm.guard.index_for", broken)
    failed = client.post("/api/webhook/ingest", json={"contacts": [{"email": "x@libre.co"}]}, headers=HEADERS)
    assert failed.status_code == 503 and failed.headers["Retry-After"] == "30"
    assert client.get("/api/stats").json()["total_contacts"] == 0
    monkeypatch.undo()

    object.__setattr__(settings, "optout_enforce_on_ingest", False)
    try:
        assert ingest(client, [{"email": "baja@cliente.co"}])["saved"] == 1
    finally:
        object.__setattr__(settings, "optout_enforce_on_ingest", True)


def test_new_exclusions_flag_scraped_contacts_export_and_purge(client):
    admin = make_admin(client)
    client.post(
        "/api/company-contacts",
        json={"company_name": "Empresa Dos", "nit": "800197268-4", "corporate_email": "info@empresados.co"},
        headers=admin,
    )
    ingest(client, [
        {"email": "a@x.co"},
        {"email": "b@x.co", "phone": "+57 300 111 2233"},
        {"email": "compras@empresados.co"},
        {"email": "libre@x.co"},
    ])

    first = client.post("/api/optout", json={"email": "a@x.co", "decline_reason": "NO_INTERESA"}, headers=admin).json()
    assert first["scraped_contacts_flagged"] == 1 and first["exclusion"]["decline_reason"] == "NO_INTERESA"
    by_phone = client.post("/api/optout", json={"email": "otro@x.co", "phone": "3001112233"}, headers=admin).json()
    assert by_phone["scraped_contacts_flagged"] == 1 and by_phone["exclusion"]["phone"] == "3001112233"
    by_nit = client.post("/api/optout", json={"email": "legal@empresados.co", "nit": "800197268"}, headers=admin).json()
    assert by_nit["scraped_contacts_flagged"] == 1

    flagged = client.get("/api/contacts", params={"suppressed": True}).json()
    assert flagged["total"] == 3
    reasons = {item["email"]: item["suppressed_reason"] for item in flagged["items"]}
    assert reasons == {"a@x.co": "email", "b@x.co": "phone", "compras@empresados.co": "company_domain"}
    assert client.get("/api/contacts", params={"suppressed": False}).json()["total"] == 1

    exported = client.get("/api/contacts/export", params={"format": "csv"}).text
    assert "libre@x.co" in exported and "a@x.co" not in exported
    full = list(csv.DictReader(io.StringIO(
        client.get("/api/contacts/export", params={"format": "csv", "include_suppressed": True}).text.lstrip("﻿")
    )))
    assert len(full) == 4 and {row["suppressed_reason"] for row in full} == {"", "email", "phone", "company_domain"}

    stats = client.get("/api/stats").json()
    assert stats["suppressed_contacts"] == 3 and stats["optout_entries"] == 3

    # Retirar una baja desmarca lo que ya no está excluido
    assert client.delete(
        f"/api/optout/{first['exclusion']['id']}", params={"reason": "Registro por error"}, headers=admin
    ).status_code == 204
    assert client.get("/api/contacts", params={"suppressed": True}).json()["total"] == 2

    preview = client.post("/api/crm/compliance/purge-suppressed", headers=admin).json()
    assert preview == {"dry_run": True, "suppressed_contacts": 2, "deleted": 0}
    purged = client.post("/api/crm/compliance/purge-suppressed", params={"dry_run": False}, headers=admin).json()
    assert purged["deleted"] == 2
    assert client.get("/api/stats").json()["total_contacts"] == 2
    actions = audit_actions()
    assert {"suppression.create", "suppression.delete", "contacts.purge_suppressed"} <= set(actions)


# --------------------------------------------------------------------------- #
# Motor de scraping
# --------------------------------------------------------------------------- #
PAGES = {
    "https://bloqueada.co/contacto": "<p>Escríbenos: gerencia@bloqueada.co</p>",
    "https://www.bloqueada.co/sedes": "<p>sede@bloqueada.co</p>",
    "https://abierta.co/contacto": "<p>ventas@abierta.co · info@abierta.co</p>",
}


def test_scraper_skips_suppressed_companies_and_contacts(client, monkeypatch):
    admin = make_admin(client)
    client.post("/api/optout", json={"email": "juridica@bloqueada.co", "nit": "900373913"}, headers=admin)
    client.post("/api/optout", json={"email": "ventas@abierta.co"}, headers=admin)
    fetched: list[str] = []

    async def fake_fetch(self, url):  # type: ignore[no-untyped-def]
        fetched.append(url)
        html = f"<html><head><title>T</title></head><body>{PAGES[url]}</body></html>"
        return FetchResult(ok=True, url=url, page=parse_html(html, "utf-8", url, url), status_code=200)

    monkeypatch.setattr(PageFetcher, "fetch", fake_fetch)
    started = client.post("/api/scrape/start", json={"urls": list(PAGES), "use_ai": False})
    assert started.status_code == 202, started.text
    for _ in range(100):
        status = client.get("/api/scrape/status").json()
        if not status["is_running"]:
            break
        time.sleep(0.05)
    assert status["status"] == "completed", status
    assert status["suppressed_urls"] == 2 and status["suppressed"] == 1 and status["saved"] == 1
    assert status["progress"] == 100.0 and status["pending"] == 0
    assert fetched == ["https://abierta.co/contacto"]  # las páginas de la empresa excluida no se descargan
    results = {r["url"]: r for r in status["recent_results"]}
    assert results["https://bloqueada.co/contacto"]["status"] == "suppressed"
    assert results["https://abierta.co/contacto"]["suppressed"] == 1
    with SessionLocal() as db:
        assert [c.email for c in db.scalars(select(Contact))] == ["info@abierta.co"]
    assert "scrape.blocked" in audit_actions()


# --------------------------------------------------------------------------- #
# /api/crm/suppressions (contrato del antiguo CRM)
# --------------------------------------------------------------------------- #
def test_crm_decline_manual_mode(client):
    admin = make_admin(client)
    operator = make_user(client, admin, "ops@empresa.co", "operator")
    viewer = make_user(client, admin, "lector@empresa.co", "viewer")
    url = "/api/crm/suppressions/decline"
    body = {"email": "Gerencia@Empresa.co", "nit": "900.373.913-4", "decline_reason": "no_interesa",
            "campaign_reference": "CAMP-2026-12"}

    created = client.post(url, json=body, headers=operator)
    assert created.status_code == 201, created.text
    data = created.json()
    assert data["status"] == "created"
    suppression = data["suppression"]
    assert suppression["email"] == "gerencia@empresa.co" and suppression["nit"] == "900373913-4"
    assert suppression["declineSource"] == "MANUAL_ADMIN" and suppression["declineReason"] == "NO_INTERESA"
    assert suppression["campaignReference"] == "CAMP-2026-12" and suppression["ipAddress"]

    again = client.post(url, json={**body, "decline_reason": "SPAM"}, headers=operator)
    assert again.status_code == 200 and again.json()["status"] == "already_suppressed"
    assert again.json()["suppression"]["declineReason"] == "NO_INTERESA"  # se conserva el original

    assert crm_error(client.post(url, json=body, headers=viewer)) == "FORBIDDEN"
    bad_dv = client.post(url, json={"email": "x@empresa.co", "nit": "900373913-5"}, headers=operator)
    assert bad_dv.status_code == 422 and crm_error(bad_dv) == "INVALID_NIT"
    bad_source = client.post(url, json={"email": "x@empresa.co", "decline_source": "API_WEBHOOK"}, headers=operator)
    assert bad_source.status_code == 422 and crm_error(bad_source) == "VALIDATION_ERROR"
    anonymous = client.post(url, json=body)
    assert anonymous.status_code == 401 and crm_error(anonymous) == "UNAUTHENTICATED"

    # Alias con la ruta original del microservicio
    legacy = client.post("/api/suppressions/decline", json={"email": "otra@empresa.co",
                                                             "decline_source": "EXTERNAL_IMPORT"}, headers=admin)
    assert legacy.status_code == 201 and legacy.json()["suppression"]["declineSource"] == "EXTERNAL_IMPORT"
    # Visible también desde /api/optout (misma tabla)
    listing = client.get("/api/optout", params={"q": "otra@"}, headers=admin).json()
    assert listing["total"] == 1 and listing["items"][0]["source"] == "import"


def test_crm_decline_signed_webhook(client):
    admin = make_admin(client)
    url = "/api/crm/suppressions/decline"
    raw, headers = signed({"email": "hook@cliente.co", "decline_reason": "SPAM", "phone": "3105550000"})
    created = client.post(url, content=raw, headers=headers)
    assert created.status_code == 201, created.text
    assert set(created.json()) == {"status", "id"}
    repeated = client.post(url, content=raw, headers=headers)
    assert repeated.status_code == 200 and repeated.json()["status"] == "already_suppressed"

    tampered = client.post(url, content=raw.replace("hook", "otro"), headers=headers)
    assert tampered.status_code == 401 and crm_error(tampered) == "INVALID_SIGNATURE"
    old_raw, old_headers = signed({"email": "viejo@cliente.co"}, timestamp=int(time.time()) - 3600)
    assert crm_error(client.post(url, content=old_raw, headers=old_headers)) == "INVALID_SIGNATURE"

    item = client.get("/api/crm/suppressions", params={"source": "API_WEBHOOK"}, headers=admin).json()["items"][0]
    assert item["email"] == "hook@cliente.co" and item["phone"] == "3105550000" and item["declineReason"] == "SPAM"
    # El teléfono de la baja también bloquea la ingesta
    assert ingest(client, [{"phone": "+57 310 555 0000"}])["suppressed"] == 1

    object.__setattr__(settings, "suppression_webhook_secret", "")
    try:
        disabled = client.post(url, content=raw, headers=headers)
        assert disabled.status_code == 404 and crm_error(disabled) == "NOT_FOUND"
    finally:
        object.__setattr__(settings, "suppression_webhook_secret", SECRET)


def test_crm_public_unsubscribe_link(client):
    admin = make_admin(client)
    info = client.get(
        "/api/crm/suppressions/unsubscribe-url", params={"email": "Lector@Cliente.co", "campaign": "dic"}, headers=admin
    ).json()
    assert info["enabled"] is True and info["headers"]["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    parsed = urlparse(info["url"])
    assert parsed.path == "/api/crm/suppressions/decline"
    token = parse_qs(parsed.query)["token"][0]

    page = client.get(parsed.path, params={"token": token})
    assert page.status_code == 200 and "l•" in page.text and "<form" in page.text
    assert "form-action 'self'" in page.headers["content-security-policy"]
    assert client.get(parsed.path, params={"token": token[:-3] + "abc"}).status_code == 400

    done = client.post(parsed.path, params={"token": token}, data={"decline_reason": "SPAM"})
    assert done.status_code == 200 and "Suscripción cancelada" in done.text
    as_json = client.post(parsed.path, params={"token": token}, json={}, headers={"Accept": "application/json"})
    assert as_json.json() == {
        "status": "unsubscribed",
        "message": "Tu correo fue retirado de nuestras comunicaciones publicitarias. No volverás a recibirlas.",
    }
    item = client.get("/api/crm/suppressions", params={"q": "lector"}, headers=admin).json()["items"][0]
    assert item["declineSource"] == "FUTURE_EMAIL_LINK" and item["declineReason"] == "SPAM"
    assert item["campaignReference"] == "dic" and item["userAgent"]

    # Un enlace de /api/optout también sirve aquí (misma firma) y viceversa
    legacy_link = client.post("/api/optout/unsubscribe-link", json={"email": "dos@cliente.co"}, headers=admin).json()
    other = parse_qs(urlparse(legacy_link["url"]).query)["token"][0]
    assert client.post("/api/suppressions/decline", params={"token": other}, json={}).status_code == 200

    object.__setattr__(settings, "optout_public_unsubscribe_enabled", False)
    try:
        assert client.get(parsed.path, params={"token": token}).status_code == 404
    finally:
        object.__setattr__(settings, "optout_public_unsubscribe_enabled", True)


def test_crm_import_list_and_eligibility(client):
    admin = make_admin(client)
    operator = make_user(client, admin, "ops@empresa.co", "operator")
    records = [
        {"email": "uno@cliente.co", "decline_reason": "OTRO", "declined_at": "2026-11-30T10:00:00Z"},
        {"email": "no-es-correo"},
        {"email": "dos@cliente.co", "nit": "900373913-0"},  # DV incorrecto
        {"email": "UNO@cliente.co"},  # repetido en el archivo
        {"email": "tres@grupo.co", "nit": "900373913-4"},
        "texto",
    ]
    assert client.post("/api/crm/suppressions/import", json={"records": records}, headers=operator).status_code == 403
    response = client.post("/api/crm/suppressions/import", json={"records": records}, headers=admin)
    assert response.status_code == 201, response.text
    summary = response.json()
    assert summary["received"] == 6 and summary["inserted"] == 2 and summary["already_suppressed"] == 0
    assert [item["index"] for item in summary["invalid"]] == [1, 2, 5]
    again = client.post("/api/crm/suppressions/import", json={"records": records[:1]}, headers=admin).json()
    assert again["inserted"] == 0 and again["already_suppressed"] == 1

    listing = client.get("/api/crm/suppressions", params={"source": "EXTERNAL_IMPORT"}, headers=operator).json()
    assert listing["total"] == 2
    uno = next(item for item in listing["items"] if item["email"] == "uno@cliente.co")
    assert uno["declinedAt"].startswith("2026-11-30") and uno["declineReason"] == "OTRO"
    assert client.get("/api/crm/suppressions", params={"q": "900373913"}, headers=operator).json()["total"] == 1
    assert crm_error(client.get("/api/crm/suppressions", params={"source": "X"}, headers=operator)) == "VALIDATION_ERROR"

    # Contactos para cada motivo de elegibilidad
    def contact(name, email, **extra):
        r = client.post("/api/company-contacts", json={"company_name": name, "corporate_email": email, **extra},
                        headers=admin)
        assert r.status_code == 201, r.text

    contact("Activa", "activa@cliente.co")
    contact("Rebota", "rebota@cliente.co", marketing_status="bounced")
    contact("Grupo", "gerencia@grupo2.co", nit="900373913")  # misma empresa (NIT) que tres@grupo.co

    def reason(email, headers=operator):
        return client.get("/api/crm/suppressions/check", params={"email": email}, headers=headers).json()

    assert reason("no-es-correo")["reason"] == "INVALID_EMAIL"
    assert reason("nadie@cliente.co") == {"allowed": False, "reason": "CONTACT_NOT_FOUND", "email": "nadie@cliente.co"}
    ok = reason("Activa@Cliente.co")
    assert ok["allowed"] is True and ok["reason"] == "OK" and ok["marketingStatus"] == "ACTIVE"
    assert reason("rebota@cliente.co")["reason"] == "CONTACT_NOT_ACTIVE"
    suppressed = reason("uno@cliente.co")
    assert suppressed["reason"] == "EMAIL_SUPPRESSED" and suppressed["suppressedAt"]
    nit = reason("gerencia@grupo2.co")
    assert nit["reason"] == "NIT_SUPPRESSED" and nit["marketingStatus"] == "UNSUBSCRIBED"
    domain = client.get("/api/crm/eligibility", params={"email": "otra@grupo.co"}, headers=HEADERS).json()
    assert domain["reason"] == "COMPANY_DOMAIN_SUPPRESSED" and domain["matchedDomain"] == "grupo.co"

    filtered = client.post(
        "/api/crm/eligibility/filter",
        json={"emails": ["activa@cliente.co", "ACTIVA@cliente.co", "uno@cliente.co", "nadie@cliente.co", "x"]},
        headers=HEADERS,
    ).json()
    assert filtered == {
        "sendable": ["activa@cliente.co"],
        "blocked": [{"email": "uno@cliente.co", "reason": "EMAIL_SUPPRESSED"},
                    {"email": "nadie@cliente.co", "reason": "CONTACT_NOT_FOUND"}],
        "invalid": ["x"],
    }
    from app.crm.marketing import can_send_marketing_email

    assert can_send_marketing_email("activa@cliente.co") is True
    assert can_send_marketing_email("uno@cliente.co") is False


def test_check_contacts_for_agents(client):
    admin = make_admin(client)
    client.post("/api/optout", json={"email": "baja@cliente.co", "phone": "3001234567"}, headers=admin)
    response = client.post(
        "/api/crm/compliance/check-contacts",
        json=[{"correo": "baja@cliente.co"}, {"telefono": "+57 300 123 4567"}, {"email": "nuevo@cliente.co"},
              {"email": "nada"}],
        headers=HEADERS,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["received"], body["allowed"], body["blocked"], body["invalid"]) == (4, 1, 2, 1)
    assert [r["reason"] for r in body["results"]] == ["SUPPRESSED_EMAIL", "SUPPRESSED_PHONE", "OK", "INVALID"]
    assert client.post("/api/crm/compliance/check-contacts", json=[]).status_code == 401
    assert client.get("/api/stats").json()["total_contacts"] == 0  # no guarda nada


# --------------------------------------------------------------------------- #
# /api/crm/auth y /api/crm/admin/users
# --------------------------------------------------------------------------- #
def test_crm_auth_and_admin_users(client):
    make_admin(client)
    logged = client.post("/api/crm/auth/login", json={"email": "admin@publicityton.co", "password": PASSWORD})
    assert logged.status_code == 200, logged.text
    body = logged.json()
    assert body["tokenType"] == "Bearer" and body["user"]["role"] == "ADMIN" and body["expiresIn"] > 0
    admin = {"Authorization": f"Bearer {body['accessToken']}"}
    me = client.get("/api/crm/auth/me", headers=admin).json()["user"]
    assert me["email"] == "admin@publicityton.co" and me["isApproved"] and "passwordHash" not in me

    requested = client.post(
        "/api/crm/auth/request-access", json={"fullName": "Nueva Persona", "email": "nueva@empresa.co", "password": PASSWORD}
    )
    assert requested.status_code == 202 and requested.json()["status"] == "pending"
    pending = client.get("/api/crm/admin/users", params={"status": "pending"}, headers=admin).json()["users"]
    assert [u["email"] for u in pending] == ["nueva@empresa.co"]
    blocked = client.post("/api/crm/auth/login", json={"email": "nueva@empresa.co", "password": PASSWORD})
    assert blocked.status_code == 403 and crm_error(blocked) == "PENDING_APPROVAL"

    approved = client.post(f"/api/crm/admin/users/{pending[0]['id']}/approve", json={"role": "OPERATOR"}, headers=admin)
    assert approved.status_code == 200 and approved.json()["user"]["role"] == "OPERATOR"
    listing = client.get("/api/crm/admin/users", params={"status": "approved"}, headers=admin).json()["users"]
    nueva = next(u for u in listing if u["email"] == "nueva@empresa.co")
    assert nueva["approvedBy"]["email"] == "admin@publicityton.co" and nueva["approvedAt"]

    created = client.post("/api/crm/admin/users", json={"fullName": "Ana Ops", "email": "ana@empresa.co"}, headers=admin)
    assert created.status_code == 201 and created.json()["user"]["role"] == "OPERATOR"
    temporary = created.json()["temporaryPassword"]
    waiting = client.post(
        "/api/crm/admin/users",
        json={"fullName": "Sin Aprobar", "email": "espera@empresa.co", "role": "viewer", "approve": False,
              "password": PASSWORD},
        headers=admin,
    )
    assert waiting.status_code == 201 and waiting.json()["user"]["isApproved"] is False
    duplicate = client.post("/api/crm/admin/users", json={"fullName": "Ana", "email": "ana@empresa.co"}, headers=admin)
    assert duplicate.status_code == 409 and crm_error(duplicate) == "DUPLICATE"

    ana = {"Authorization": f"Bearer {client.post('/api/crm/auth/login', json={'email': 'ana@empresa.co', 'password': temporary}).json()['accessToken']}"}
    changed = client.post(
        "/api/crm/auth/change-password", json={"currentPassword": temporary, "newPassword": "OtraClave2027x"}, headers=ana
    )
    assert changed.status_code == 200 and changed.json()["status"] == "ok"
    ana = {"Authorization": f"Bearer {changed.json()['accessToken']}"}
    assert client.get("/api/crm/auth/me", headers=ana).status_code == 200

    ana_id = created.json()["user"]["id"]
    revoked = client.post(f"/api/crm/admin/users/{ana_id}/revoke", headers=admin)
    assert revoked.status_code == 200 and revoked.json()["user"]["isActive"] is False
    cut = client.get("/api/crm/auth/me", headers=ana)
    assert cut.status_code == 403 and crm_error(cut) == "ACCESS_REVOKED"
    assert client.post(f"/api/crm/admin/users/{ana_id}/restore", headers=admin).json()["user"]["isActive"] is True

    admin_id = me["id"]
    assert crm_error(client.post(f"/api/crm/admin/users/{admin_id}/revoke", headers=admin)) == "SELF_REVOKE"
    assert crm_error(client.patch(f"/api/crm/admin/users/{admin_id}/role", json={"role": "VIEWER"}, headers=admin)) == "SELF_DEMOTE"
    assert crm_error(client.patch(f"/api/crm/admin/users/{ana_id}/role", json={"role": "JEFE"}, headers=admin)) == "VALIDATION_ERROR"
    assert client.patch(f"/api/crm/admin/users/{ana_id}/role", json={"role": "viewer"}, headers=admin).json()["user"]["role"] == "VIEWER"

    reset = client.post(f"/api/crm/admin/users/{ana_id}/reset-password", headers=admin).json()
    assert client.post("/api/crm/auth/login", json={"email": "ana@empresa.co", "password": reset["temporaryPassword"]}).status_code == 200

    viewer = login(client, "ana@empresa.co", reset["temporaryPassword"])
    assert crm_error(client.get("/api/crm/admin/users", headers=viewer)) == "FORBIDDEN"
    assert crm_error(client.get("/api/crm/admin/users")) == "UNAUTHENTICATED"
    # Alias con la ruta original y 404 con formato CRM
    assert client.get("/api/admin/users", headers=admin).status_code == 200
    missing = client.post("/api/crm/admin/users/00000000-0000-0000-0000-000000000000/approve", headers=admin)
    assert missing.status_code == 404 and crm_error(missing) == "NOT_FOUND"
    # Las rutas del backend siguen con su formato original
    assert "error" not in client.get("/api/users").json()


# --------------------------------------------------------------------------- #
# Auditoría, logs, cabeceras y resumen
# --------------------------------------------------------------------------- #
def test_audit_trail_logs_and_headers(client):
    admin = make_admin(client)
    register(client, "pendiente@empresa.co")
    client.post(f"/api/users/{user_id(client, admin, 'pendiente@empresa.co')}/approve", headers=admin)
    client.post("/api/optout", json={"email": "baja@cliente.co"}, headers=admin)
    client.post("/api/auth/login", json={"email": "admin@publicityton.co", "password": "mala-clave-1"})

    response = client.get("/api/crm/audit", headers={**admin, "X-Request-ID": "prueba-123"})
    assert response.status_code == 200 and response.headers["x-request-id"] == "prueba-123"
    events = response.json()["items"]
    actions = {event["action"] for event in events}
    assert {"user.admin_enabled", "auth.login", "auth.access_requested", "user.approve", "suppression.create",
            "auth.login_failed"} <= actions
    approve = next(event for event in events if event["action"] == "user.approve")
    assert approve["actor_label"] == "admin@publicityton.co" and approve["ip_address"] and approve["request_id"]
    assert approve["details"]["email"] == "pendiente@empresa.co"
    only_users = client.get("/api/crm/audit", params={"action": "user.*"}, headers=admin).json()["items"]
    assert only_users and all(e["action"].startswith("user.") for e in only_users)
    exported = client.get("/api/crm/audit/export", params={"action": "suppression.create"}, headers=admin)
    assert exported.status_code == 200 and "baja@cliente.co" in exported.text
    viewer = make_user(client, admin, "lector@empresa.co", "viewer")
    assert client.get("/api/crm/audit", headers=viewer).status_code == 403

    audit_logs = client.get("/api/logs", params={"category": "audit"}).json()
    assert any("user.approve" in item["message"] for item in audit_logs["items"])
    assert {"crm", "audit"} <= set(audit_logs["categories"])

    crm = client.get("/api/crm")
    assert crm.json()["module"] == "crm" and crm.headers["content-security-policy"].startswith("default-src 'none'")
    assert crm.headers["x-content-type-options"] == "nosniff"
    docs = client.get("/docs")
    assert docs.status_code == 200 and "content-security-policy" not in docs.headers
    assert client.get("/api/meta").json()["crm"]["enforce_on_ingest"] is True

    summary = client.get("/api/crm/summary", headers=viewer).json()
    assert summary["suppressions"]["total"] == 1 and summary["suppressions"]["by_source"]["MANUAL_ADMIN"] == 1
    assert summary["users"]["active"] == 3 and summary["enforcement"]["ingest"] is True


def test_company_contacts_crm_fields(client):
    admin = make_admin(client)
    created = client.post(
        "/api/company-contacts",
        json={"company_name": "Lead SAS", "corporate_email": "lead@lead.co", "lead_source": "WEB_FORM",
              "tags": [" VIP ", "construcción", "vip", ""]},
        headers=admin,
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["lead_source"] == "WEB_FORM" and body["tags"] == ["construcción", "vip"]
    other = client.post("/api/company-contacts", json={"company_name": "Otra", "corporate_email": "o@otra.co"},
                        headers=admin).json()
    assert other["lead_source"] == "MANUAL" and other["tags"] == []
    assert client.post("/api/company-contacts", json={"company_name": "Mal", "corporate_email": "m@mal.co",
                                                      "lead_source": "TELEPATIA"}, headers=admin).status_code == 422
    assert client.get("/api/company-contacts", params={"tag": "VIP"}, headers=admin).json()["total"] == 1
    assert client.get("/api/company-contacts", params={"tag": "Construcción"}, headers=admin).json()["total"] == 1
    assert client.get("/api/company-contacts", params={"tag": "nada"}, headers=admin).json()["total"] == 0
    assert client.get("/api/company-contacts", params={"lead_source": "MANUAL"}, headers=admin).json()["total"] == 1
    patched = client.patch(f"/api/company-contacts/{body['id']}", json={"tags": "a, b", "lead_source": "EVENT"},
                           headers=admin).json()
    assert patched["tags"] == ["a", "b"] and patched["lead_source"] == "EVENT"
    assert {"company_contact.create", "company_contact.update"} <= set(audit_actions())


# --------------------------------------------------------------------------- #
# Solo PostgreSQL
# --------------------------------------------------------------------------- #
postgres_only = pytest.mark.skipif(not is_postgres(engine), reason="requiere TEST_DATABASE_URL de PostgreSQL")


@postgres_only
def test_database_enforces_crm_user_rules(client):
    make_admin(client)
    with engine.begin() as conn:
        admin_id = conn.execute(text("SELECT id FROM app_users WHERE role = 'admin'")).scalar()
    hashed = "$argon2id$v=19$m=65536,t=3,p=4$" + "x" * 40

    def run(sql, **params):
        with engine.begin() as conn:
            conn.execute(text(sql), params)

    # Aprobar sin aprobador cuando ya existe un admin: lo rechaza la base
    with pytest.raises(Exception, match="approved_by es obligatorio"):
        run("INSERT INTO app_users (full_name, email, password_hash, role, is_approved) "
            "VALUES ('X', 'x@empresa.co', :h, 'viewer', true)", h=hashed)
    # Con un admin aprobado y activo como aprobador sí
    run("INSERT INTO app_users (full_name, email, password_hash, role, is_approved, approved_by) "
        "VALUES ('Y', 'y@empresa.co', :h, 'viewer', true, :a)", h=hashed, a=admin_id)
    # El aprobador debe ser admin
    with engine.begin() as conn:
        viewer_id = conn.execute(text("SELECT id FROM app_users WHERE email = 'y@empresa.co'")).scalar()
    with pytest.raises(Exception, match="Solo un administrador"):
        run("INSERT INTO app_users (full_name, email, password_hash, role, is_approved, approved_by) "
            "VALUES ('Z', 'z@empresa.co', :h, 'viewer', true, :a)", h=hashed, a=viewer_id)
    # La auditoría de la aprobación no se reescribe
    run("UPDATE app_users SET approved_at = '2000-01-01' WHERE email = 'y@empresa.co'")
    with engine.begin() as conn:
        assert conn.execute(text("SELECT approved_at > '2001-01-01' FROM app_users WHERE email = 'y@empresa.co'")).scalar()
    # Último admin: no se desactiva, degrada ni borra
    for sql in ("UPDATE app_users SET is_active = false WHERE id = :a",
                "UPDATE app_users SET role = 'viewer' WHERE id = :a",
                "DELETE FROM app_users WHERE id = :a"):
        with pytest.raises(Exception, match="último administrador"):
            run(sql, a=admin_id)
    # Bitácora de solo inserción
    with pytest.raises(Exception, match="no se modifica"):
        run("UPDATE audit_events SET summary = 'x'")
    with pytest.raises(Exception, match="no se modifica"):
        run("DELETE FROM audit_events")


@postgres_only
@pytest.mark.skipif(not triggers_link_blocks(), reason="solo con ambos bloques en la misma base")
def test_sql_marketing_function_and_contact_link(client):
    admin = make_admin(client)
    created = client.post("/api/company-contacts", json={"company_name": "SQL", "corporate_email": "sql@sql.co"},
                          headers=admin).json()
    with engine.begin() as conn:
        assert conn.execute(text("SELECT can_send_marketing_email('SQL@sql.co')")).scalar() is True
        conn.execute(text("INSERT INTO optout.excluded_contacts (email, phone) VALUES ('sql@sql.co', '+57 300 000 1111')"))
        row = conn.execute(text("SELECT contact_id, phone_key FROM optout.excluded_contacts")).one()
        assert str(row.contact_id) == created["id"] and row.phone_key == "3000001111"
        assert conn.execute(text("SELECT can_send_marketing_email('sql@sql.co')")).scalar() is False
        assert conn.execute(text("SELECT optout.is_phone_excluded('3000001111')")).scalar() is True


@postgres_only
def test_models_match_sql_schema_including_crm(client):
    from app.models import CompanyContact

    with engine.connect() as conn:
        for model in (AuditEvent, CompanyContact):
            rows = conn.execute(
                text("SELECT column_name, is_nullable FROM information_schema.columns "
                     "WHERE table_schema = 'public' AND table_name = :t"),
                {"t": model.__tablename__},
            ).all()
            assert {name: nullable == "YES" for name, nullable in rows} == {
                c.name: c.nullable for c in model.__table__.columns
            }, model.__tablename__


@pytest.mark.skipif(not os.getenv("TEST_CRM_SOURCE_URL"), reason="requiere TEST_CRM_SOURCE_URL (base del antiguo CRM)")
@postgres_only
def test_crm_import_from_legacy_database(client):
    """Crea el esquema real del CRM (Node/Prisma), carga datos y los importa al backend."""
    from pathlib import Path

    from argon2 import PasswordHasher
    from sqlalchemy import create_engine

    from app.config import normalize_database_url
    from app.crm.migrate import import_from_crm

    source_url = os.environ["TEST_CRM_SOURCE_URL"]
    assert "test" in source_url, "usa una base exclusiva para pruebas"
    source = create_engine(normalize_database_url(source_url))
    schema = (Path(__file__).parent / "fixtures" / "crm_legacy_schema.sql").read_text(encoding="utf-8")
    # Mismos parámetros que @node-rs/argon2 en el CRM (19 MiB, 2 iteraciones, 1 hilo)
    node_hash = PasswordHasher(memory_cost=19456, time_cost=2, parallelism=1).hash("ClaveDelCrm2026!")
    with source.begin() as conn:
        conn.exec_driver_sql("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        conn.connection.driver_connection.cursor().execute(schema)
    with source.begin() as conn:
        admin_id = conn.execute(text(
            "INSERT INTO app_users (full_name, email, password_hash, role, is_approved) "
            "VALUES ('Admin CRM', 'Admin@CRM.co', :h, 'ADMIN', true) RETURNING id"), {"h": node_hash}).scalar()
        conn.execute(text(
            "INSERT INTO app_users (full_name, email, password_hash, role, is_approved, approved_by) "
            "VALUES ('Operadora', 'ops@crm.co', :h, 'OPERATOR', true, :a)"), {"h": node_hash, "a": admin_id})
        conn.execute(text(
            "INSERT INTO app_users (full_name, email, password_hash) VALUES ('Pendiente', 'pend@crm.co', :h)"),
            {"h": node_hash})
        conn.execute(text(
            "INSERT INTO company_contacts (company_name, nit, corporate_email, phone_number, contact_person_name, "
            "industry_sector, city, country, website_url, lead_source, tags, created_by) VALUES "
            "('DIAN', '800197268-4', 'contacto@dian.gov.co', '3001234567', 'Mesa', 'Gobierno', 'Bogotá', "
            "'Colombia', 'dian.gov.co', 'SCRAPING', ARRAY['VIP','gobierno'], :a), "
            "('Otra', NULL, 'otra@otra.co', NULL, NULL, NULL, NULL, 'Perú', NULL, 'API', '{}', :a)"), {"a": admin_id})
        conn.execute(text(
            "INSERT INTO unsubscribed_contacts (email, nit, decline_reason, decline_source, campaign_reference, "
            "ip_address, user_agent) VALUES ('contacto@dian.gov.co', '800197268-4', 'NO_INTERESA', 'FUTURE_EMAIL_LINK', "
            "'CAMP-1', '10.0.0.1', 'Mozilla')"))

    dry = import_from_crm(source_url, dry_run=True)
    assert (dry.users.imported, dry.company_contacts.imported, dry.suppressions.imported) == (3, 2, 1)
    with SessionLocal() as db:  # la simulación no escribe nada
        from app.models import AppUser

        assert db.scalar(select(func.count(AppUser.id))) == 0

    report = import_from_crm(source_url)
    assert (report.users.imported, report.company_contacts.imported, report.suppressions.imported) == (3, 2, 1)
    assert report.users.skipped == 0
    again = import_from_crm(source_url)
    assert (again.users.imported, again.users.skipped, again.suppressions.skipped) == (0, 3, 1)

    # La contraseña del CRM sigue funcionando; la cuenta pendiente sigue pendiente
    crm_admin = login(client, "admin@crm.co", "ClaveDelCrm2026!")
    ops = client.post("/api/crm/auth/login", json={"email": "ops@crm.co", "password": "ClaveDelCrm2026!"}).json()
    assert ops["user"]["role"] == "OPERATOR" and ops["user"]["approvedById"] == str(admin_id)
    assert client.post("/api/auth/login", json={"email": "pend@crm.co", "password": "ClaveDelCrm2026!"}).status_code == 403

    contacts = {c["corporate_email"]: c for c in client.get("/api/company-contacts", headers=crm_admin).json()["items"]}
    dian = contacts["contacto@dian.gov.co"]
    assert (dian["nit"], dian["nit_dv"], dian["country"], dian["contact_name"]) == ("800197268", 4, "CO", "Mesa")
    assert dian["lead_source"] == "SCRAPING" and dian["tags"] == ["gobierno", "vip"]
    assert dian["marketing_status"] == "unsubscribed" and dian["website"].endswith("dian.gov.co")
    assert contacts["otra@otra.co"]["country"] == "PE"
    item = client.get("/api/crm/suppressions", headers=crm_admin).json()["items"][0]
    assert item["declineSource"] == "FUTURE_EMAIL_LINK" and item["nit"] == "800197268-4"
    assert item["ipAddress"] == "10.0.0.1" and item["contactId"] == dian["id"]
    assert "crm.import" in audit_actions()
