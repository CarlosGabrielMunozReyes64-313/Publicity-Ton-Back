"""Usuarios registrados (aprobación), contactos empresariales y lista de exclusión.

Se ejecutan contra SQLite por defecto y contra PostgreSQL con TEST_DATABASE_URL
(ver tests/conftest.py).
"""

from __future__ import annotations

import io
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import select, text

from app.config import settings
from app.core import accounts
from app.core.nit import NitError, format_nit, nit_check_digit, normalize_nit
from app.core.optout import is_email_excluded
from app.database import SessionLocal, engine, is_postgres, optout_engine, triggers_link_blocks
from app.models import CompanyContact
from tests.conftest import HEADERS

PASSWORD = "ClaveSegura2026"


# --------------------------------------------------------------------------- #
# Utilidades
# --------------------------------------------------------------------------- #
def make_admin(client, email: str = "admin@publicityton.co") -> dict[str, str]:
    with SessionLocal() as db:
        accounts.create_admin(db, email=email, full_name="Admin Principal", password=PASSWORD)
    return login(client, email)


def login(client, email: str, password: str = PASSWORD) -> dict[str, str]:
    response = client.post("/api/auth/login", json={"email": email, "password": password})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def register(client, email: str, name: str = "Persona Nueva") -> None:
    response = client.post("/api/auth/register", json={"full_name": name, "email": email, "password": PASSWORD})
    assert response.status_code == 202, response.text


def user_id(client, admin: dict[str, str], email: str) -> str:
    items = client.get("/api/users", params={"q": email}, headers=admin).json()["items"]
    return next(item["id"] for item in items if item["email"] == email)


def make_user(client, admin: dict[str, str], email: str, role: str) -> dict[str, str]:
    register(client, email)
    uid = user_id(client, admin, email)
    assert client.post(f"/api/users/{uid}/approve", json={"role": role}, headers=admin).status_code == 200
    return login(client, email)


def code(response) -> str:
    return response.json()["detail"]["code"]


# --------------------------------------------------------------------------- #
# NIT
# --------------------------------------------------------------------------- #
def test_nit_rules():
    assert nit_check_digit("800197268") == 4  # NIT de la DIAN
    assert normalize_nit("800.197.268-4") == ("800197268", 4)
    assert normalize_nit(" 800197268 ") == ("800197268", 4)
    assert normalize_nit("12-3456789", "US") == ("12-3456789", None)
    assert format_nit("800197268", 4) == "800197268-4"
    with pytest.raises(NitError):
        normalize_nit("800197268-5")
    with pytest.raises(NitError):
        normalize_nit("ABC123", "CO")


# --------------------------------------------------------------------------- #
# Registro, aprobación y bloqueo de acceso
# --------------------------------------------------------------------------- #
def test_registration_requires_admin_approval(client):
    admin = make_admin(client)
    register(client, "nuevo@empresa.co")

    blocked = client.post("/api/auth/login", json={"email": "nuevo@empresa.co", "password": PASSWORD})
    assert blocked.status_code == 403 and code(blocked) == "PENDING_APPROVAL"
    wrong = client.post("/api/auth/login", json={"email": "nuevo@empresa.co", "password": "otra-clave-123"})
    assert wrong.status_code == 401 and code(wrong) == "INVALID_CREDENTIALS"

    listing = client.get("/api/users", params={"status": "pending"}, headers=admin).json()
    assert listing["pending"] == 1 and listing["items"][0]["status"] == "pending"

    uid = listing["items"][0]["id"]
    approved = client.post(f"/api/users/{uid}/approve", json={"role": "operator"}, headers=admin)
    assert approved.status_code == 200
    body = approved.json()
    assert body["is_approved"] and body["role"] == "operator" and body["approved_by"] and body["approved_at"]

    me = client.get("/api/auth/me", headers=login(client, "nuevo@empresa.co")).json()
    assert me["email"] == "nuevo@empresa.co" and me["status"] == "active"


def test_register_does_not_reveal_existing_accounts_and_checks_password(client):
    make_admin(client)
    first = client.post("/api/auth/register", json={"full_name": "Otro", "email": "admin@publicityton.co", "password": PASSWORD})
    assert first.status_code == 202
    weak = client.post("/api/auth/register", json={"full_name": "Débil", "email": "debil@empresa.co", "password": "corta"})
    assert weak.status_code == 422 and code(weak) == "WEAK_PASSWORD"


def test_deactivation_revokes_access_immediately(client):
    admin = make_admin(client)
    operator = make_user(client, admin, "ops@empresa.co", "operator")
    assert client.get("/api/company-contacts", headers=operator).status_code == 200

    uid = user_id(client, admin, "ops@empresa.co")
    assert client.post(f"/api/users/{uid}/deactivate", headers=admin).json()["status"] == "disabled"

    revoked = client.get("/api/company-contacts", headers=operator)
    assert revoked.status_code == 403 and code(revoked) == "ACCOUNT_DISABLED"
    relogin = client.post("/api/auth/login", json={"email": "ops@empresa.co", "password": PASSWORD})
    assert relogin.status_code == 403 and code(relogin) == "ACCOUNT_DISABLED"

    assert client.post(f"/api/users/{uid}/activate", headers=admin).json()["status"] == "active"
    login(client, "ops@empresa.co")


def test_admin_rules(client):
    admin = make_admin(client)
    me = client.get("/api/auth/me", headers=admin).json()
    self_block = client.post(f"/api/users/{me['id']}/deactivate", headers=admin)
    assert self_block.status_code == 409 and code(self_block) == "SELF_LOCKOUT"
    demote = client.patch(f"/api/users/{me['id']}", json={"role": "viewer"}, headers=admin)
    assert demote.status_code == 409

    viewer = make_user(client, admin, "lector@empresa.co", "viewer")
    assert client.get("/api/users", headers=viewer).status_code == 403
    assert client.get("/api/users").status_code == 401

    # Solo se rechazan solicitudes pendientes
    register(client, "spam@empresa.co")
    pending_id = user_id(client, admin, "spam@empresa.co")
    assert client.delete(f"/api/users/{pending_id}", headers=admin).status_code == 204
    approved_id = user_id(client, admin, "lector@empresa.co")
    assert code(client.delete(f"/api/users/{approved_id}", headers=admin)) == "ALREADY_APPROVED"


def test_create_user_reset_and_change_password(client):
    admin = make_admin(client)
    created = client.post(
        "/api/users", json={"full_name": "Ana Ops", "email": "ana@empresa.co", "role": "operator"}, headers=admin
    )
    assert created.status_code == 201
    temporary = created.json()["temporary_password"]
    assert created.json()["user"]["status"] == "active"
    old_session = login(client, "ana@empresa.co", temporary)

    changed = client.post(
        "/api/auth/change-password",
        json={"current_password": temporary, "new_password": "NuevaClave2027"},
        headers=old_session,
    )
    assert changed.status_code == 200
    assert code(client.get("/api/auth/me", headers=old_session)) == "SESSION_REVOKED"
    new_session = {"Authorization": f"Bearer {changed.json()['access_token']}"}
    assert client.get("/api/auth/me", headers=new_session).status_code == 200

    uid = created.json()["user"]["id"]
    reset = client.post(f"/api/users/{uid}/reset-password", headers=admin).json()
    assert client.get("/api/auth/me", headers=new_session).status_code == 401
    login(client, "ana@empresa.co", reset["temporary_password"])


def test_login_rate_limit(client):
    make_admin(client)
    for _ in range(settings.login_max_attempts):
        client.post("/api/auth/login", json={"email": "admin@publicityton.co", "password": "mala-clave-1"})
    limited = client.post("/api/auth/login", json={"email": "admin@publicityton.co", "password": PASSWORD})
    assert limited.status_code == 429 and "Retry-After" in limited.headers


def test_bootstrap_first_admin(client):
    object.__setattr__(settings, "admin_api_key", "clave-admin-panel")
    try:
        payload = {"full_name": "Primer Admin", "email": "root@empresa.co", "password": PASSWORD}
        assert client.post("/api/auth/bootstrap-admin", json=payload).status_code == 401
        created = client.post("/api/auth/bootstrap-admin", json=payload, headers={"X-Admin-Key": "clave-admin-panel"})
        assert created.status_code == 201 and created.json()["user"]["role"] == "admin"
        again = client.post("/api/auth/bootstrap-admin", json=payload, headers={"X-Admin-Key": "clave-admin-panel"})
        assert again.status_code == 409

        # El token de un admin aprobado también abre el panel de scraping (ADMIN_API_KEY activa)
        token = {"Authorization": f"Bearer {created.json()['access_token']}"}
        assert client.get("/api/stats").status_code == 401
        assert client.get("/api/stats", headers=token).status_code == 200
        assert client.get("/api/stats", headers={"X-Admin-Key": "clave-admin-panel"}).status_code == 200
    finally:
        object.__setattr__(settings, "admin_api_key", "")


# --------------------------------------------------------------------------- #
# Contactos empresariales
# --------------------------------------------------------------------------- #
def test_company_contacts_crud_and_permissions(client):
    admin = make_admin(client)
    operator = make_user(client, admin, "ops@empresa.co", "operator")
    viewer = make_user(client, admin, "lector@empresa.co", "viewer")

    payload = {
        "company_name": "  Dirección de Impuestos  ",
        "nit": "800.197.268-4",
        "corporate_email": " Contacto@DIAN.gov.co ",
        "phone_number": "+57 (601) 307 8064",
        "contact_name": "Mesa de ayuda",
        "role_title": "Atención",
        "industry": "Gobierno",
        "city": "Bogotá",
        "website": "dian.gov.co",
    }
    assert client.post("/api/company-contacts", json=payload, headers=viewer).status_code == 403
    created = client.post("/api/company-contacts", json=payload, headers=operator)
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["company_name"] == "Dirección de Impuestos"
    assert (body["nit"], body["nit_dv"], body["nit_formatted"]) == ("800197268", 4, "800197268-4")
    assert body["corporate_email"] == "contacto@dian.gov.co"
    assert body["phone_number"] == "+576013078064"
    assert body["website"] == "https://dian.gov.co" and body["country"] == "CO"
    assert body["marketing_status"] == "active" and body["created_by"]

    duplicate = client.post("/api/company-contacts", json={**payload, "nit": "800197268"}, headers=operator)
    assert duplicate.status_code == 409 and code(duplicate) == "NIT_DUPLICATE"
    bad_dv = client.post("/api/company-contacts", json={**payload, "nit": "900123456-0"}, headers=operator)
    assert bad_dv.status_code == 422
    no_channel = client.post(
        "/api/company-contacts", json={"company_name": "Sin datos", "nit": "900373913"}, headers=operator
    )
    assert no_channel.status_code == 422

    foreign = client.post(
        "/api/company-contacts",
        json={"company_name": "Acme Inc", "nit": "12-3456789", "country": "us", "corporate_email": "sales@acme.com"},
        headers=operator,
    ).json()
    assert foreign["nit"] == "12-3456789" and foreign["nit_dv"] is None and foreign["country"] == "US"

    contact_id = body["id"]
    listing = client.get("/api/company-contacts", params={"q": "800.197"}, headers=viewer).json()
    assert listing["total"] == 1 and listing["items"][0]["id"] == contact_id
    assert client.get("/api/company-contacts", params={"q": "acme"}, headers=viewer).json()["total"] == 1
    assert client.get("/api/company-contacts", params={"mine": True}, headers=viewer).json()["total"] == 0

    patched = client.patch(
        f"/api/company-contacts/{contact_id}",
        json={"city": "Medellín", "secondary_phone": "3001234567", "marketing_status": "bounced", "notes": "  "},
        headers=operator,
    )
    assert patched.status_code == 200
    assert patched.json()["city"] == "Medellín" and patched.json()["marketing_status"] == "bounced"
    assert patched.json()["notes"] is None
    empty_name = client.patch(f"/api/company-contacts/{contact_id}", json={"company_name": None}, headers=operator)
    assert empty_name.status_code == 422
    clear_channels = client.patch(
        f"/api/company-contacts/{contact_id}", json={"corporate_email": None, "phone_number": None}, headers=operator
    )
    assert clear_channels.status_code == 422 and code(clear_channels) == "CHANNEL_REQUIRED"

    assert client.delete(f"/api/company-contacts/{contact_id}", headers=operator).status_code == 403
    assert client.delete(f"/api/company-contacts/{contact_id}", headers=admin).status_code == 204
    assert client.get(f"/api/company-contacts/{contact_id}", headers=viewer).status_code == 404


# --------------------------------------------------------------------------- #
# Lista de exclusión
# --------------------------------------------------------------------------- #
def _contact(client, headers, name, email, nit=None, **extra):
    response = client.post(
        "/api/company-contacts",
        json={"company_name": name, "corporate_email": email, "nit": nit, **extra},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_exclusion_marks_contacts_and_blocks_reactivation(client):
    admin = make_admin(client)
    operator = make_user(client, admin, "ops@empresa.co", "operator")
    ventas = _contact(client, operator, "Otra SAS", "ventas@otra.co", "900373913")
    _contact(client, operator, "Otra SAS sucursal", "compras@otra-sucursal.co")

    created = client.post(
        "/api/optout",
        json={"email": "VENTAS@otra.co", "reason": "Pidió no recibir publicidad"},
        headers=operator,
    )
    assert created.status_code == 201, created.text
    assert created.json()["created"] is True and created.json()["contacts_affected"] == 1
    again = client.post("/api/optout", json={"email": "ventas@otra.co"}, headers=operator)
    assert again.status_code == 200 and again.json()["created"] is False

    current = client.get(f"/api/company-contacts/{ventas['id']}", headers=operator).json()
    assert current["marketing_status"] == "unsubscribed"

    reactivate = client.patch(
        f"/api/company-contacts/{ventas['id']}", json={"marketing_status": "active"}, headers=operator
    )
    assert reactivate.status_code == 409 and code(reactivate) == "CONTACT_EXCLUDED"

    # Un contacto nuevo con un correo excluido nace como 'unsubscribed'; pedir 'active' se rechaza
    clone = _contact(client, operator, "Clon", "ventas@otra.co")
    assert clone["marketing_status"] == "unsubscribed"
    forced = client.post(
        "/api/company-contacts",
        json={"company_name": "Clon 2", "corporate_email": "ventas@otra.co", "marketing_status": "active"},
        headers=operator,
    )
    assert forced.status_code == 409

    eligibility = client.get(f"/api/company-contacts/{ventas['id']}/marketing-eligibility", headers=operator).json()
    assert eligibility["can_send"] is False and eligibility["reason"] == "EMAIL_EXCLUDED"

    assert is_email_excluded(" Ventas@Otra.co ") is True
    assert is_email_excluded("nadie@otra.co") is False

    # Retirar la exclusión: solo admin y con motivo; el contacto sigue dado de baja hasta reactivarlo
    exclusion_id = created.json()["exclusion"]["id"]
    assert client.delete(f"/api/optout/{exclusion_id}", params={"reason": "Registro por error"}, headers=operator).status_code == 403
    assert client.delete(f"/api/optout/{exclusion_id}", headers=admin).status_code == 422
    assert client.delete(f"/api/optout/{exclusion_id}", params={"reason": "Registro por error"}, headers=admin).status_code == 204
    still = client.get(f"/api/company-contacts/{ventas['id']}", headers=operator).json()
    assert still["marketing_status"] == "unsubscribed"
    back = client.patch(f"/api/company-contacts/{ventas['id']}", json={"marketing_status": "active"}, headers=operator)
    assert back.status_code == 200 and back.json()["marketing_status"] == "active"


def test_exclusion_by_nit_covers_whole_company(client):
    admin = make_admin(client)
    _contact(client, admin, "DIAN", "contacto@dian.gov.co", "800197268-4")
    response = client.post(
        "/api/optout", json={"email": "juridica@dian.gov.co", "nit": "800.197.268-4"}, headers=admin
    )
    assert response.status_code == 201
    assert response.json()["exclusion"]["nit"] == "800197268"
    assert response.json()["contacts_affected"] == 1
    listing = client.get("/api/company-contacts", params={"marketing_status": "unsubscribed"}, headers=admin).json()
    assert listing["total"] == 1

    check = client.get("/api/optout/check", params={"email": "otra@dian.gov.co", "nit": "800197268"}, headers=admin)
    assert check.json()["excluded"] is True and check.json()["matched_by"] == "nit"


def test_check_endpoints_auth(client):
    admin = make_admin(client)
    client.post("/api/optout", json={"email": "no-publicidad@cliente.co"}, headers=admin)

    assert client.get("/api/optout/check", params={"email": "x@cliente.co"}).status_code == 401
    bad_key = client.get("/api/optout/check", params={"email": "x@cliente.co"}, headers={"X-API-Key": "mala"})
    assert bad_key.status_code == 401
    by_key = client.get("/api/optout/check", params={"email": "No-Publicidad@cliente.co"}, headers=HEADERS).json()
    assert by_key == {
        "email": "no-publicidad@cliente.co",
        "nit": None,
        "excluded": True,
        "matched_by": "email",
        "declined_at": by_key["declined_at"],
        "source": "manual",
    }
    batch = client.post(
        "/api/optout/check-batch",
        json={"emails": ["no-publicidad@cliente.co", "si@cliente.co", "SI@cliente.co", "no-es-correo"]},
        headers=admin,
    ).json()
    assert batch == {"sendable": ["si@cliente.co"], "excluded": ["no-publicidad@cliente.co"], "invalid": ["no-es-correo"]}


def test_import_json_csv_and_webhook(client):
    admin = make_admin(client)
    operator = make_user(client, admin, "ops@empresa.co", "operator")
    _contact(client, admin, "Cliente Uno", "uno@cliente.co")
    client.post("/api/optout", json={"email": "ya@cliente.co"}, headers=admin)

    rows = [
        {"email": "uno@cliente.co", "reason": "Llamada", "declined_at": "2026-11-30"},
        {"email": "UNO@cliente.co"},
        {"email": "ya@cliente.co"},
        {"email": "no-valido"},
        {"email": "dos@cliente.co", "nit": "abc$$"},
    ]
    assert client.post("/api/optout/import", json={"items": rows}, headers=operator).status_code == 403
    summary = client.post("/api/optout/import", json={"items": rows}, headers=admin).json()
    assert summary["received"] == 5
    assert summary["inserted"] == 1 and summary["already_excluded"] == 1 and summary["duplicates_in_file"] == 1
    assert [item["row"] for item in summary["invalid"]] == [4, 5]
    assert summary["contacts_affected"] == 1

    csv_text = "Correo;NIT;Motivo;Fecha\ntres@cliente.co;900.373.913-4;Respondió STOP;30/11/2026\ncuatro@cliente.co;;;\n"
    upload = client.post(
        "/api/optout/import/csv",
        files={"file": ("bajas.csv", io.BytesIO(csv_text.encode("utf-8")), "text/csv")},
        headers=admin,
    )
    assert upload.status_code == 200, upload.text
    assert upload.json()["inserted"] == 2
    listing = client.get("/api/optout", params={"q": "900373913"}, headers=operator).json()
    assert listing["total"] == 1 and listing["items"][0]["reason"] == "Respondió STOP"
    assert listing["items"][0]["source"] == "import"

    hook = client.post("/api/optout/webhook", json={"email": "cinco@cliente.co", "campaign_ref": "nov-2026"}, headers=HEADERS)
    assert hook.status_code == 200 and hook.json()["inserted"] == 1
    hook_batch = client.post(
        "/api/optout/webhook",
        json={"items": [{"email": "seis@cliente.co"}, {"email": "cinco@cliente.co"}]},
        headers=HEADERS,
    ).json()
    assert hook_batch["inserted"] == 1 and hook_batch["already_excluded"] == 1
    assert client.post("/api/optout/webhook", json={"email": "x@cliente.co"}).status_code == 401
    sources = {item["email"]: item["source"] for item in client.get("/api/optout", headers=admin).json()["items"]}
    assert sources["cinco@cliente.co"] == "webhook" and sources["ya@cliente.co"] == "manual"


def test_public_unsubscribe_link(client):
    admin = make_admin(client)
    link = client.post(
        "/api/optout/unsubscribe-link", json={"email": "Lector@Cliente.co", "campaign_ref": "dic-2026"}, headers=admin
    ).json()
    assert link["enabled"] is True and link["list_unsubscribe_header"].startswith("<http")
    token = parse_qs(urlparse(link["url"]).query)["token"][0]

    page = client.get("/api/optout/unsubscribe", params={"token": token})
    assert page.status_code == 200 and "lector@cliente.co" in page.text and "<form" in page.text
    assert client.get("/api/optout/unsubscribe", params={"token": token[:-2] + "xx"}).status_code == 400

    done = client.post("/api/optout/unsubscribe", params={"token": token}, data={"List-Unsubscribe": "One-Click"})
    assert done.status_code == 200
    check = client.get("/api/optout/check", params={"email": "lector@cliente.co"}, headers=admin).json()
    assert check["excluded"] is True and check["source"] == "future_email_unsubscribe"
    item = client.get("/api/optout", params={"q": "lector"}, headers=admin).json()["items"][0]
    assert item["campaign_ref"] == "dic-2026"
    # Repetir el clic no duplica
    assert client.post("/api/optout/unsubscribe", params={"token": token}).status_code == 200
    assert client.get("/api/optout", headers=admin).json()["total"] == 1


def test_resync_applies_list_to_contacts_inserted_outside_the_api(client):
    admin = make_admin(client)
    client.post("/api/optout", json={"email": "fuera@cliente.co"}, headers=admin)
    # Inserción directa (como haría un script o una importación SQL)
    with SessionLocal() as db:
        db.add(CompanyContact(company_name="Directa", corporate_email="fuera@cliente.co"))
        db.commit()
    resync = client.post("/api/optout/resync", headers=admin)
    assert resync.status_code == 200
    with SessionLocal() as db:
        status_value = db.scalar(select(CompanyContact.marketing_status).where(CompanyContact.company_name == "Directa"))
    assert status_value.value == "unsubscribed"
    expected_mode = "database_triggers" if triggers_link_blocks() else "application"
    assert resync.json()["mode"] == expected_mode


def test_health_reports_both_databases(client):
    health = client.get("/api/health").json()
    assert health["database"] == "ok" and health["optout_database"] == "ok"
    meta = client.get("/api/meta").json()
    assert meta["database"]["optout_mode"] in {"schema", "database"}


# --------------------------------------------------------------------------- #
# Solo PostgreSQL
# --------------------------------------------------------------------------- #
postgres_only = pytest.mark.skipif(not is_postgres(engine), reason="requiere TEST_DATABASE_URL de PostgreSQL")


@postgres_only
def test_models_match_sql_schema(client):
    """Los modelos SQLAlchemy y sql/postgres_schema.sql describen las mismas columnas."""
    from app.models import AppUser
    from app.models_optout import ExcludedContact

    def columns(target_engine, schema, table):
        with target_engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT column_name, is_nullable FROM information_schema.columns "
                    "WHERE table_schema = :schema AND table_name = :table"
                ),
                {"schema": schema, "table": table},
            ).all()
        return {name: nullable == "YES" for name, nullable in rows}

    for model, target_engine, schema in (
        (AppUser, engine, "public"),
        (CompanyContact, engine, "public"),
        (ExcludedContact, optout_engine, "optout"),
    ):
        table = model.__table__
        expected = {column.name: column.nullable for column in table.columns}
        assert columns(target_engine, schema, table.name) == expected, table.name


@postgres_only
def test_schema_script_is_idempotent(client):
    from app.database import apply_postgres_schema

    assert apply_postgres_schema()
    assert apply_postgres_schema()


@postgres_only
@pytest.mark.skipif(not triggers_link_blocks(), reason="solo con ambos bloques en la misma base")
def test_database_triggers_without_the_api(client):
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO company_contacts (company_name, nit, corporate_email) VALUES ('SQL', '900.373.913-4', 'A@SQL.co')")
        )
        conn.execute(text("INSERT INTO optout.excluded_contacts (email, source) VALUES (' a@sql.CO ', 'manual')"))
        row = conn.execute(text("SELECT nit, nit_dv, corporate_email, marketing_status FROM company_contacts")).one()
        assert tuple(row) == ("900373913", 4, "a@sql.co", "unsubscribed")
        assert conn.execute(text("SELECT optout.is_email_excluded('A@sql.co')")).scalar() is True
        assert conn.execute(text("SELECT count(*) FROM v_marketing_sendable_contacts")).scalar() == 0
