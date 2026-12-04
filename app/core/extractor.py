"""Limpieza de HTML (BeautifulSoup4) y pre-extracción con regex de correos y teléfonos."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import parse_qs, unquote, urlparse

from bs4 import BeautifulSoup

from app.core.normalizer import NormalizedContact, normalize_email, normalize_phone, phone_digits

_REMOVE_TAGS = ("script", "style", "noscript", "template", "svg", "canvas", "iframe", "object", "embed")

_EMAIL_TEXT_RE = re.compile(r"[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9.\-]{1,253}\.[A-Za-z]{2,24}")
_AT_OBFUSCATION_RE = re.compile(r"\s*[\[\(\{<]\s*(?:at|arroba|@)\s*[\]\)\}>]\s*", re.IGNORECASE)
_DOT_OBFUSCATION_RE = re.compile(r"\s*[\[\(\{<]\s*(?:dot|punto|\.)\s*[\]\)\}>]\s*", re.IGNORECASE)

_PHONE_TEXT_RE = re.compile(r"(?<![\w+/])(\+?\(?\d[\d\s().\-]{5,22}\d)(?![\w/])")
_DATE_LIKE_RE = re.compile(r"^\d{1,4}[./\-]\d{1,2}[./\-]\d{1,4}$")
_THOUSANDS_RE = re.compile(r"^\d{1,3}(?:[.,]\d{3})+$")
_YEAR_RANGE_RE = re.compile(r"^(?:19|20)\d{2}\s*[-–]\s*(?:19|20)\d{2}$")
_PHONE_CONTEXT_RE = re.compile(
    r"(tel[eé]?f?o?n?o?s?|tel\.|t[eé]l|phone|m[oó]vil|mobile|celular|cel\.?|whats\s?app|wa\b|fax|pbx|"
    r"ll[aá]m[ae]|llamar|call|contact[oa]?|l[ií]nea|hotline|☎|📞|📱)",
    re.IGNORECASE,
)


@dataclass
class PageData:
    url: str
    final_url: str
    title: str
    text: str
    link_emails: list[str] = field(default_factory=list)
    link_phones: list[str] = field(default_factory=list)
    emails: list[str] = field(default_factory=list)
    phones_strict: list[str] = field(default_factory=list)
    phones_loose: list[str] = field(default_factory=list)
    _search_blob: str = ""
    _digits_blob: str = ""

    @property
    def has_candidates(self) -> bool:
        return bool(self.emails or self.phones_loose)

    def regex_contacts(self) -> list[NormalizedContact]:
        """Contactos de alta confianza para el modo solo-regex (sin IA)."""
        contacts = [NormalizedContact(email=e, phone=None, source_url=self.final_url) for e in self.emails]
        contacts += [NormalizedContact(email=None, phone=p, source_url=self.final_url) for p in self.phones_strict]
        return contacts

    def contains_email(self, email: str) -> bool:
        return email.lower() in self._search_blob

    def contains_phone(self, phone: str) -> bool:
        digits = phone_digits(phone)
        if not digits:
            return False
        tail = digits[-7:]
        return tail in self._digits_blob


def _decode_cloudflare_email(encoded: str) -> str | None:
    try:
        key = int(encoded[:2], 16)
        chars = [chr(int(encoded[i : i + 2], 16) ^ key) for i in range(2, len(encoded), 2)]
        return "".join(chars)
    except (ValueError, IndexError):
        return None


def _unique(seq) -> list:
    seen = set()
    out = []
    for item in seq:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def deobfuscate(text: str) -> str:
    text = _AT_OBFUSCATION_RE.sub("@", text)
    text = _DOT_OBFUSCATION_RE.sub(".", text)
    return text


def extract_emails(text: str) -> list[str]:
    found = []
    for match in _EMAIL_TEXT_RE.findall(deobfuscate(text)):
        email = normalize_email(match)
        if email:
            found.append(email)
    return _unique(found)


def _valid_phone_match(raw: str) -> bool:
    candidate = raw.strip()
    if _DATE_LIKE_RE.match(candidate) or _THOUSANDS_RE.match(candidate) or _YEAR_RANGE_RE.match(candidate):
        return False
    digits = phone_digits(candidate)
    if len(digits) < 7 or len(digits) > 15:
        return False
    # Rechaza cadenas con demasiados separadores consecutivos (probablemente números sueltos unidos)
    if re.search(r"\s{2,}", candidate):
        return False
    return True


def extract_phones(text: str) -> tuple[list[str], list[str]]:
    """Devuelve (estrictos, amplios). Estrictos = con prefijo + o con contexto telefónico cercano."""
    strict: list[str] = []
    loose: list[str] = []
    for match in _PHONE_TEXT_RE.finditer(text):
        raw = match.group(1)
        if not _valid_phone_match(raw):
            continue
        phone = normalize_phone(raw)
        if not phone:
            continue
        loose.append(phone)
        context = text[max(0, match.start() - 40) : match.start()]
        if raw.lstrip().startswith("+") or _PHONE_CONTEXT_RE.search(context):
            strict.append(phone)
    return _unique(strict), _unique(loose)


def _phones_from_href(href: str) -> str | None:
    lowered = href.lower()
    if lowered.startswith(("tel:", "callto:", "sms:")):
        return normalize_phone(href.split(":", 1)[1])
    if "wa.me/" in lowered:
        path = urlparse(href).path.strip("/")
        return normalize_phone("+" + path.split("/")[0]) if path else None
    if "whatsapp.com/send" in lowered or "whatsapp://send" in lowered:
        query = parse_qs(urlparse(href).query)
        phone = (query.get("phone") or [None])[0]
        return normalize_phone("+" + phone.lstrip("+")) if phone else None
    return None


def parse_html(raw: bytes | str, encoding: str | None, url: str, final_url: str | None = None) -> PageData:
    """Limpia el HTML (sin <script>/<style>) y pre-extrae correos y teléfonos."""
    if isinstance(raw, bytes):
        soup = BeautifulSoup(raw, "html.parser", from_encoding=encoding)
    else:
        soup = BeautifulSoup(raw, "html.parser")

    title = ""
    if soup.title and soup.title.string:
        title = soup.title.string.strip()[:300]

    link_emails: list[str] = []
    link_phones: list[str] = []

    # Correos protegidos por Cloudflare
    for node in soup.select("[data-cfemail]"):
        decoded = _decode_cloudflare_email(node.get("data-cfemail", ""))
        email = normalize_email(decoded) if decoded else None
        if email:
            link_emails.append(email)
            node.replace_with(f" {email} ")

    for anchor in soup.find_all("a", href=True):
        href = unquote(anchor["href"].strip())
        lowered = href.lower()
        if lowered.startswith("mailto:"):
            for part in href[7:].split("?")[0].split(","):
                email = normalize_email(part)
                if email:
                    link_emails.append(email)
        elif "/cdn-cgi/l/email-protection#" in lowered:
            decoded = _decode_cloudflare_email(href.split("#", 1)[1])
            email = normalize_email(decoded) if decoded else None
            if email:
                link_emails.append(email)
        else:
            phone = _phones_from_href(href)
            if phone:
                link_phones.append(phone)

    for tag in soup(_REMOVE_TAGS):
        tag.decompose()

    text = soup.get_text(" ", strip=True)
    text = re.sub(r"\s+", " ", text).strip()

    deobfuscated = deobfuscate(text)
    text_emails = extract_emails(deobfuscated)
    strict, loose = extract_phones(text)

    emails = _unique(link_emails + text_emails)
    phones_strict = _unique(link_phones + strict)
    phones_loose = _unique(link_phones + loose)

    page = PageData(
        url=url,
        final_url=final_url or url,
        title=title,
        text=text,
        link_emails=_unique(link_emails),
        link_phones=_unique(link_phones),
        emails=emails,
        phones_strict=phones_strict,
        phones_loose=phones_loose,
    )
    page._search_blob = (deobfuscated + " " + " ".join(emails)).lower()
    page._digits_blob = phone_digits(text) + "|" + "|".join(phone_digits(p) for p in phones_loose)
    return page


def build_ai_context(page: PageData, max_chars: int) -> str:
    """Recorta el texto priorizando cabecera, pie de página y fragmentos alrededor de candidatos."""
    text = page.text
    if len(text) <= max_chars:
        return text
    head_len = int(max_chars * 0.3)
    tail_len = int(max_chars * 0.3)
    budget = max_chars - head_len - tail_len
    snippets: list[str] = []
    lowered = text.lower()
    needles = list(page.emails) + [p.lstrip("+")[-7:] for p in page.phones_loose]
    used = 0
    for needle in needles:
        idx = lowered.find(needle.lower())
        if idx == -1:
            continue
        start = max(0, idx - 160)
        end = min(len(text), idx + len(needle) + 160)
        snippet = text[start:end]
        if used + len(snippet) > budget:
            break
        snippets.append(snippet)
        used += len(snippet)
    parts = [text[:head_len]]
    if snippets:
        parts.append(" … ".join(snippets))
    parts.append(text[-tail_len:])
    return "\n…\n".join(parts)
