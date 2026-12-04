from app.core.extractor import parse_html
from app.core.normalizer import normalize_email, normalize_phone, split_url_text
from app.core.providers import find_contacts


def test_normalize_email():
    assert normalize_email("  Info@Empresa.COM ") == "info@empresa.com"
    assert normalize_email("mailto:ventas@empresa.co?subject=hola") == "ventas@empresa.co"
    assert normalize_email("logo@2x.png") is None
    assert normalize_email("user@example.com") is None
    assert normalize_email("no-es-correo") is None


def test_normalize_phone():
    assert normalize_phone("+57 (300) 123-4567") == "+573001234567"
    assert normalize_phone("tel:0057 300 123 4567") == "+573001234567"
    assert normalize_phone("(601) 555 1234") == "6015551234"
    assert normalize_phone(3001234567) == "3001234567"
    assert normalize_phone("123") is None
    assert normalize_phone("0000000000") is None


def test_split_urls():
    urls = split_url_text("empresa.com\nhttps://empresa.com\nhttp://otra.co/contacto, nada")
    assert urls == ["https://empresa.com", "http://otra.co/contacto"]


def test_parse_html_extracts_and_cleans():
    html = b"""<html><head><title>Demo</title><script>var a='oculto@script.com'</script></head>
    <body><a href="mailto:ventas@demo.co">mail</a> soporte [at] demo [dot] co
    <span data-cfemail="422b2c242d02262f2d6c212d">x</span>
    Tel: +57 601 555 1234 Precio 1.250.000 Fecha 2024-05-12</body></html>"""
    page = parse_html(html, "utf-8", "https://demo.co")
    assert "oculto@script.com" not in page.emails
    assert {"ventas@demo.co", "soporte@demo.co", "info@dmo.co"} <= set(page.emails)  # mailto, ofuscado y Cloudflare
    assert "+576015551234" in page.phones_strict
    assert all("250000" not in p for p in page.phones_loose)


def test_find_contacts_variants():
    assert find_contacts('```json\n{"contacts": [{"email": "a@b.co"}]}\n```') == [{"email": "a@b.co"}]
    assert find_contacts({"data": '{"output": {"contacts": []}}'}) == []
    assert find_contacts({"status": "success"}) is None
    assert find_contacts({"emails": ["a@b.co"], "phones": ["+573001234567"]}) == [
        {"email": "a@b.co", "phone": None},
        {"email": None, "phone": "+573001234567"},
    ]
