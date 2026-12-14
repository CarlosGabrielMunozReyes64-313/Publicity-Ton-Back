"""Plantillas de correo sin IA: variables, botones, pie legal y cabeceras de baja de un clic."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from urllib.parse import quote

from app.chat import codes
from app.config import settings
from app.core.classify import countryName_es, host_of, sectorName_es
from app.core.tokens import create_unsubscribe_token
from app.mail.links import make_button_token

VARIABLES: dict[str, str] = {
    "sitio": "Dominio del sitio web del contacto (ej.: ferreteriaelmartillo.com.co)",
    "correo": "Correo del contacto",
    "pais": "País del contacto (ej.: Colombia)",
    "sector": "Sector del contacto (ej.: Ferreterías)",
    "nivel": "Nivel Parze (A, B o C)",
}

_VAR_RE = re.compile(r"\{\{\s*([a-zA-Z_]+)\s*\}\}")


@dataclass(frozen=True)
class Recipient:
    email: str
    source_url: str | None = None
    country: str | None = None
    sector: str | None = None
    level: str | None = None


@dataclass(frozen=True)
class Rendered:
    subject: str
    text: str
    html: str
    unsubscribe_url: str


def variables_for(recipient: Recipient) -> dict[str, str]:
    site = host_of(recipient.source_url) or recipient.email.rsplit("@", 1)[-1]
    return {
        "sitio": site,
        "correo": recipient.email,
        "pais": countryName_es(recipient.country) if recipient.country else "",
        "sector": sectorName_es(recipient.sector) if recipient.sector else "",
        "nivel": recipient.level or "",
    }


def fill(template: str, values: dict[str, str]) -> str:
    return _VAR_RE.sub(lambda m: values.get(m.group(1).lower(), ""), template or "")


def public_base() -> str:
    return settings.public_base_url


def unsubscribe_url(email: str, campaign_ref: str) -> str:
    token = create_unsubscribe_token(email, campaign_ref)
    return f"{public_base()}/api/optout/unsubscribe?token={quote(token)}"


def button_url(enrollment_id: int, step_key: str, button_key: str) -> str:
    return f"{public_base()}/api/mail/r/{make_button_token(enrollment_id, step_key, button_key)}"


def _paragraphs_html(text: str) -> str:
    blocks = [b.strip() for b in re.split(r"\n\s*\n", text.strip()) if b.strip()]
    return "".join(
        f'<p style="margin:0 0 14px">{html.escape(b).replace(chr(10), "<br>")}</p>' for b in blocks
    )


def render_step(
    step: dict,
    recipient: Recipient,
    *,
    enrollment_id: int,
    route_id: int,
    physical_address: str,
    chat_links: bool = False,
) -> Rendered:
    values = variables_for(recipient)
    subject = fill(step.get("subject", ""), values).strip() or "(sin asunto)"
    body = fill(step.get("body", ""), values)
    unsub = unsubscribe_url(recipient.email, f"ruta-{route_id}")
    buttons = [
        (b.get("label", "").strip(), button_url(enrollment_id, step.get("key", ""), b.get("key", "")))
        for b in step.get("buttons", [])
        if b.get("label", "").strip()
    ]
    address = physical_address.strip()
    chats = codes.chat_links(enrollment_id) if chat_links else []

    text_parts = [body.strip()]
    if buttons:
        text_parts.append("\n".join(f"{label}: {url}" for label, url in buttons))
    if chats:
        text_parts.append("¿Prefieres escribirnos por chat?\n" + "\n".join(f"{label}: {url}" for label, url in chats))
    footer_text = []
    if address:
        footer_text.append(address)
    footer_text.append(f"Si no quieres recibir más correos: {unsub}")
    text_parts.append("--\n" + "\n".join(footer_text))
    text = "\n\n".join(p for p in text_parts if p)

    buttons_html = "".join(
        f'<a href="{html.escape(url)}" style="display:inline-block;margin:0 8px 10px 0;padding:11px 18px;'
        f'border-radius:8px;background:{"#1d4ed8" if i == 0 else "#eef2f7"};color:{"#ffffff" if i == 0 else "#1d2433"};'
        f'text-decoration:none;font-weight:600">{html.escape(label)}</a>'
        for i, (label, url) in enumerate(buttons)
    )
    chats_html = " · ".join(
        f'<a href="{html.escape(url)}" style="color:#1d4ed8;font-weight:600">{html.escape(label)}</a>' for label, url in chats
    )
    footer_html = (
        (f"{html.escape(address)}<br>" if address else "")
        + f'<a href="{html.escape(unsub)}" style="color:#5b6476">Darme de baja de estos correos</a>'
    )
    document = (
        '<!DOCTYPE html><html lang="es"><head><meta charset="utf-8"></head>'
        '<body style="margin:0;padding:0;background:#ffffff">'
        '<div style="max-width:600px;margin:0 auto;padding:24px 20px;font:15px/1.6 -apple-system,'
        'Segoe UI,Roboto,Arial,sans-serif;color:#1d2433">'
        f"{_paragraphs_html(body)}"
        + (f'<div style="margin:18px 0 8px">{buttons_html}</div>' if buttons_html else "")
        + (f'<p style="margin:6px 0 0;font-size:14px">¿Prefieres escribirnos por chat? {chats_html}</p>' if chats_html else "")
        + f'<hr style="border:0;border-top:1px solid #e3e7ee;margin:24px 0 12px">'
        f'<p style="margin:0;font-size:12px;color:#5b6476">{footer_html}</p>'
        "</div></body></html>"
    )
    return Rendered(subject=subject, text=text, html=document, unsubscribe_url=unsub)


def build_message(rendered: Rendered, *, to: str, from_email: str, from_name: str, reply_to: str | None) -> EmailMessage:
    message = EmailMessage()
    message["Subject"] = rendered.subject
    message["From"] = formataddr((from_name, from_email)) if from_name else from_email
    message["To"] = to
    if reply_to:
        message["Reply-To"] = reply_to
    domain = from_email.rsplit("@", 1)[-1] or None
    message["Message-ID"] = make_msgid(domain=domain)
    # Baja en un clic (RFC 8058): Gmail y Yahoo la exigen en correos publicitarios
    message["List-Unsubscribe"] = f"<{rendered.unsubscribe_url}>"
    message["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    message.set_content(rendered.text)
    message.add_alternative(rendered.html, subtype="html")
    return message
