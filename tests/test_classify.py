"""Clasificación de contactos por país y sector (perfil Parze y deducción)."""

from sqlalchemy import select

from app.core.backfill import classify_existing
from app.core.classify import (
    SOURCE_INFERRED,
    SOURCE_NONE,
    SOURCE_PROFILE,
    classify_contact,
    classify_page,
    country_from_phone,
    parse_profile,
    sector_from_url,
)
from app.database import SessionLocal
from app.models import Contact
from tests.conftest import HEADERS


def test_parse_profile_from_batch_id():
    profile = parse_profile("parze-A-MX-ferreterias")
    assert (profile.country, profile.sector, profile.level, profile.source) == ("MX", "ferreterias", "A", SOURCE_PROFILE)
    assert parse_profile("parze-B-HISP-moda").country == "HISP"
    # Lotes del motor interno y de los webhooks no traen perfil
    assert parse_profile("3adc0a9d02f9-b0001") is None
    assert parse_profile("n8n-20261211153000-a1b2c3") is None
    assert parse_profile(None) is None


def test_country_from_domain_email_and_phone():
    assert classify_contact(email=None, phone=None, source_url="https://tienda.com.co/contacto").country == "CO"
    assert classify_contact(email="ventas@empresa.es", phone=None, source_url=None).country == "ES"
    assert country_from_phone("+525512345678") == "MX"
    assert country_from_phone("+18095551234") == "DO"
    assert country_from_phone("+13055551234") == "US"
    assert country_from_phone("573001234567") == "CO"
    assert country_from_phone("3001234567") is None  # sin indicativo: ambiguo


def test_sector_from_url_words():
    assert sector_from_url("https://ferreteriaelmartillo.com.co/contacto") == "ferreterias"
    assert sector_from_url("https://www.drogueriasanjorge.com/") == "droguerias"
    assert sector_from_url("https://miamipizza.com/menu") == "restaurantes"
    assert sector_from_url(None, "hola@petshopfeliz.es") == "mascotas"
    # Palabras cortas dentro de otras no cuentan («pet» en «competencia», «market» en «marketing»)
    assert sector_from_url("https://competencia.com.ar") is None
    assert sector_from_url("https://agenciamarketing.com/home") is None


def test_classify_page_uses_text_as_hint():
    hint = classify_page(
        "https://lapola.com",
        "Restaurante La Pola - Bogotá",
        "Somos un restaurante en Bogotá, Colombia. Nuestros restaurantes abren todos los días en Bogotá.",
    )
    assert (hint.country, hint.sector) == ("CO", "restaurantes")
    unknown = classify_page("https://agencia.com", "Agencia", "Usa nuestro servicio de marketing digital.")
    assert unknown.empty
    contact = classify_contact(email="info@lapola.com", phone=None, source_url="https://lapola.com", hint=hint)
    assert (contact.country, contact.sector, contact.source) == ("CO", "restaurantes", SOURCE_INFERRED)


def test_ingest_stores_classification_and_filters(client):
    client.post(
        "/api/webhook/ingest",
        json={
            "service_origin": "custom_agent",
            "batch_id": "parze-A-MX-ferreterias",
            "contacts": [{"email": "ventas@ferremax.mx", "source_url": "https://ferremax.mx"}],
        },
        headers=HEADERS,
    )
    client.post(
        "/api/webhook/ingest",
        json={
            "service_origin": "n8n",
            "contacts": [
                {"email": "contacto@drogueriaalemana.com.co", "source_url": "https://drogueriaalemana.com.co"},
                {"email": "hola@agencia.com", "source_url": "https://agencia.com"},
            ],
        },
        headers=HEADERS,
    )
    items = {c["email"]: c for c in client.get("/api/contacts", params={"page_size": 50}).json()["items"]}
    assert items["ventas@ferremax.mx"]["country"] == "MX"
    assert items["ventas@ferremax.mx"]["sector"] == "ferreterias"
    assert items["ventas@ferremax.mx"]["prospect_level"] == "A"
    assert items["ventas@ferremax.mx"]["class_source"] == SOURCE_PROFILE
    assert items["contacto@drogueriaalemana.com.co"]["country"] == "CO"
    assert items["contacto@drogueriaalemana.com.co"]["sector"] == "droguerias"
    assert items["contacto@drogueriaalemana.com.co"]["class_source"] == SOURCE_INFERRED
    assert items["hola@agencia.com"]["class_source"] == SOURCE_NONE

    assert client.get("/api/contacts", params={"country": "mx"}).json()["total"] == 1
    assert client.get("/api/contacts", params={"sector": "droguerias"}).json()["total"] == 1
    assert client.get("/api/contacts", params={"country": "unknown"}).json()["total"] == 1
    assert client.get("/api/contacts", params={"level": "a"}).json()["total"] == 1

    stats = client.get("/api/stats").json()
    assert stats["by_country"] == {"MX": 1, "CO": 1, "unknown": 1}
    assert stats["by_sector"]["ferreterias"] == 1 and stats["by_sector"]["unknown"] == 1
    assert stats["classified_contacts"] == 2 and stats["classification_pending"] == 0

    csv_text = client.get("/api/contacts/export", params={"format": "csv", "country": "CO"}).text
    header = csv_text.lstrip("﻿").splitlines()[0]
    assert header.endswith("country,sector,prospect_level,class_source")
    assert "drogueriaalemana" in csv_text and "ferremax" not in csv_text

    meta = client.get("/api/meta").json()
    assert meta["classification"]["countries"]["CO"] == "Colombia"
    assert meta["classification"]["sectors"]["ferreterias"] == "Ferreterías"


def test_backfill_classifies_old_contacts(client):
    with SessionLocal() as db:
        db.add_all(
            [
                Contact(email="a@floristeriarosas.com.pe", service_origin="internal_scraper", batch_id="abc-b0001"),
                Contact(email="b@x.com", service_origin="custom_agent", batch_id="parze-B-ES-moda"),
                Contact(phone="+5491112345678", service_origin="gemini"),
                Contact(email="c@gmail.com", service_origin="n8n"),
            ]
        )
        db.commit()
    assert client.get("/api/stats").json()["classification_pending"] == 4
    assert classify_existing(page_size=2) == 4
    with SessionLocal() as db:
        rows = {c.email or c.phone: c for c in db.scalars(select(Contact))}
    assert (rows["a@floristeriarosas.com.pe"].country, rows["a@floristeriarosas.com.pe"].sector) == ("PE", "floristerias")
    assert (rows["b@x.com"].country, rows["b@x.com"].sector, rows["b@x.com"].prospect_level) == ("ES", "moda", "B")
    assert rows["+5491112345678"].country == "AR"
    assert rows["c@gmail.com"].class_source == SOURCE_NONE
    assert client.get("/api/stats").json()["classification_pending"] == 0
    # Una segunda pasada no vuelve a tocar lo ya clasificado
    assert classify_existing() == 0
