"""Lectura de los correos que llegan a la bandeja: respuestas, respuestas automáticas y rebotes.

Funciones puras (sin base de datos), para poder probarlas con correos de ejemplo:

- `parse(raw)` → `Incoming`: remitente, Message-ID, a qué correo responde, texto nuevo (sin la
  parte citada), si es automático y, si es un rebote, qué direcciones fallaron.
- `classify(texto)` → `unsubscribe` · `not_interested` · `interested` · `other`.

La clasificación es por frases en español, inglés y portugués, y solo mira lo que la persona
escribió (se quita el correo original citado, que lleva los botones «Me interesa / No me interesa»).
Ante la duda devuelve `other`: la ruta igual se detiene y alguien lo revisa en el panel.
"""

from __future__ import annotations

import html
import re
import unicodedata
from dataclasses import dataclass, field
from email import message_from_bytes, policy
from email.message import Message
from email.parser import HeaderParser
from email.utils import parseaddr

from app.core.normalizer import normalize_email

Intent = str  # unsubscribe | not_interested | interested | other

INTENT_ES = {
    "unsubscribe": "pidió la baja",
    "not_interested": "no interesado",
    "interested": "interesado",
    "other": "otra respuesta",
}

_MSGID_RE = re.compile(r"<[^<>\s]+>")


@dataclass
class Incoming:
    from_email: str | None
    subject: str
    message_id: str | None
    reply_to_ids: list[str] = field(default_factory=list)  # In-Reply-To + References
    text: str = ""  # lo que escribió la persona (sin la parte citada)
    automatic: bool = False  # fuera de la oficina, avisos automáticos, listas
    bounce: bool = False
    failed_recipients: list[str] = field(default_factory=list)  # rebotes definitivos (5.x.x)
    original_ids: list[str] = field(default_factory=list)  # Message-ID del correo que rebotó


# --------------------------------------------------------------------------- #
# Lectura del correo
# --------------------------------------------------------------------------- #
def _ids(value: str | None) -> list[str]:
    return _MSGID_RE.findall(str(value or ""))


def _header(msg: Message, name: str) -> str:
    try:
        value = msg.get(name)
    except Exception:  # noqa: BLE001 - cabeceras mal formadas
        return ""
    return str(value or "").strip()


def _decode_part(part: Message) -> str:
    try:
        content = part.get_content()  # type: ignore[attr-defined]
        if isinstance(content, str):
            return content
    except Exception:  # noqa: BLE001 - juegos de caracteres raros
        pass
    payload = part.get_payload(decode=True)
    if isinstance(payload, bytes):
        charset = part.get_content_charset() or "utf-8"
        try:
            return payload.decode(charset, errors="replace")
        except LookupError:
            return payload.decode("utf-8", errors="replace")
    return str(payload or "")


def _html_to_text(markup: str) -> str:
    markup = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", markup)
    markup = re.sub(r"(?is)<blockquote\b.*?</blockquote>", "\n", markup)  # lo citado
    markup = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>|</tr>", "\n", markup)
    markup = re.sub(r"(?s)<[^>]+>", " ", markup)
    return html.unescape(markup)


def _body_text(msg: Message) -> str:
    plain: str | None = None
    rich: str | None = None
    for part in msg.walk():
        if part.is_multipart():
            continue
        if (part.get_content_disposition() or "") == "attachment":
            continue
        ctype = part.get_content_type()
        if ctype == "text/plain" and plain is None:
            plain = _decode_part(part)
        elif ctype == "text/html" and rich is None:
            rich = _html_to_text(_decode_part(part))
    return plain if plain is not None else (rich or "")


_REPLY_HEADER_RE = re.compile(
    r"(escribi[oó]|wrote|escreveu|a [ée]crit)\s*:?\s*$",
    re.IGNORECASE,
)
_SEPARATOR_RE = re.compile(
    r"^\s*(-{2,}\s*(mensaje original|original message|mensagem original|forwarded message|mensaje reenviado)\s*-{2,}"
    r"|_{10,}|-{10,})\s*$",
    re.IGNORECASE,
)
_FIELD_RE = re.compile(r"^\s*\*?(de|from|enviado|sent|fecha|date|para|to|asunto|subject|cc)\s*:\*?", re.IGNORECASE)


def strip_quoted(text: str) -> str:
    """Deja solo lo nuevo: corta en «El … escribió:», en «-----Mensaje original-----», en el
    bloque «De: / Enviado: / Para:» de Outlook y quita las líneas que empiezan por «>»."""
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    kept: list[str] = []
    for index, line in enumerate(lines):
        stripped = line.strip()
        if _SEPARATOR_RE.match(line):
            break
        if _REPLY_HEADER_RE.search(stripped):
            # «El lun, 14 dic 2026 a las 10:00, Laura (<laura@parze.co>) escribió:» (a veces en dos líneas)
            if kept and re.match(r"^\s*(el|on|em|le)\s", kept[-1], re.IGNORECASE) and not _REPLY_HEADER_RE.search(kept[-1]):
                kept.pop()
            break
        if _FIELD_RE.match(line):
            following = [l for l in lines[index + 1 : index + 6] if l.strip()]
            if sum(1 for l in following if _FIELD_RE.match(l)) >= 2:
                break
        if stripped.startswith(">"):
            continue
        kept.append(line)
    return "\n".join(kept).strip()


_AUTO_SUBJECT_RE = re.compile(
    r"^\s*(respuesta autom[aá]tica|automatic reply|auto(matic)?[ -]?reply|autoreply|auto:|out of (the )?office|"
    r"fuera de (la )?oficina|ausente|estoy de vacaciones|resposta autom[aá]tica|aus[eê]ncia|r[ée]ponse automatique|"
    r"absence|vacation|vacaciones)",
    re.IGNORECASE,
)
_BOUNCE_FROM_RE = re.compile(r"^(mailer-daemon|postmaster|mail-daemon|mailerdaemon)@", re.IGNORECASE)
_BOUNCE_SUBJECT_RE = re.compile(
    r"(undeliver|delivery status notification \(failure\)|delivery has failed|mail delivery failed|"
    r"returned mail|failure notice|no se puede entregar|no se pudo entregar|error de entrega|"
    r"mensaje no entregado|n[aã]o entregue|undelivered mail returned)",
    re.IGNORECASE,
)


def _is_automatic(msg: Message) -> bool:
    auto_submitted = _header(msg, "Auto-Submitted").lower()
    if auto_submitted and auto_submitted != "no":
        return True
    if _header(msg, "X-Autoreply") or _header(msg, "X-Autorespond") or _header(msg, "X-Autoresponder"):
        return True
    if _header(msg, "X-Auto-Response-Suppress").lower() in ("all", "oof", "autoreply"):
        return True
    if _header(msg, "Precedence").lower() in ("auto_reply", "bulk", "junk", "list"):
        return True
    if _header(msg, "List-Id") or _header(msg, "List-Unsubscribe"):
        return True  # boletines y listas: nunca son la respuesta de una persona
    return bool(_AUTO_SUBJECT_RE.match(_header(msg, "Subject")))


def _address(value: str) -> str | None:
    text = str(value or "").strip()
    if ";" in text:  # «rfc822; correo@dominio»
        text = text.split(";", 1)[1]
    return normalize_email(text.strip().strip("<>"))


def _bounce_details(msg: Message) -> tuple[bool, list[str], list[str]]:
    """(es_rebote, direcciones con fallo definitivo, Message-ID del correo original)."""
    report = msg.get_content_type() == "multipart/report" and (msg.get_param("report-type") or "").lower() == "delivery-status"
    sender = parseaddr(_header(msg, "From"))[1]
    looks_like = bool(_BOUNCE_FROM_RE.match(sender or "")) and bool(_BOUNCE_SUBJECT_RE.search(_header(msg, "Subject")))
    if not (report or looks_like):
        return False, [], []
    failed: list[str] = []
    soft_only = False
    original_ids: list[str] = []
    for part in msg.walk():
        ctype = part.get_content_type()
        if ctype == "message/delivery-status":
            blocks = part.get_payload()
            if not isinstance(blocks, list):
                blocks = []
            for block in blocks:
                if not isinstance(block, Message):
                    continue
                recipient = _address(_header(block, "Final-Recipient") or _header(block, "Original-Recipient"))
                action = _header(block, "Action").lower()
                code = _header(block, "Status")
                if not recipient:
                    continue
                if action == "failed" or code.startswith("5"):
                    if not code.startswith("4"):
                        failed.append(recipient)
                elif action in ("delayed", "delivered", "relayed", "expanded") or code.startswith("4"):
                    soft_only = True
        elif ctype == "message/rfc822":
            inner = part.get_payload()
            if isinstance(inner, list) and inner and isinstance(inner[0], Message):
                original_ids += _ids(_header(inner[0], "Message-ID"))
        elif ctype == "text/rfc822-headers":
            headers = HeaderParser().parsestr(_decode_part(part))
            original_ids += _ids(headers.get("Message-ID"))
    for value in str(_header(msg, "X-Failed-Recipients")).split(","):
        address = _address(value)
        if address:
            failed.append(address)
    if not failed and soft_only:
        return True, [], []  # aviso de retraso: no es un rebote definitivo
    if not failed and not report:
        # Rebote sin informe estándar: se identifica por el Message-ID del correo original citado
        found = re.search(r"(?im)^message-id:\s*(<[^>]+>)", _body_text(msg))
        if found:
            original_ids.append(found.group(1))
    return True, sorted(set(failed)), list(dict.fromkeys(original_ids))


def parse(raw: bytes) -> Incoming:
    msg = message_from_bytes(raw, policy=policy.default)
    from_email = normalize_email(parseaddr(_header(msg, "From"))[1] or "")
    bounce, failed, original_ids = _bounce_details(msg)
    reply_ids = _ids(_header(msg, "In-Reply-To")) + _ids(_header(msg, "References"))
    message_ids = _ids(_header(msg, "Message-ID"))
    incoming = Incoming(
        from_email=from_email,
        subject=_header(msg, "Subject"),
        message_id=message_ids[0][:255] if message_ids else None,
        reply_to_ids=list(dict.fromkeys(reply_ids)),
        bounce=bounce,
        failed_recipients=failed,
        original_ids=original_ids,
    )
    if bounce:
        return incoming
    incoming.automatic = _is_automatic(msg)
    incoming.text = strip_quoted(_body_text(msg))
    return incoming


# --------------------------------------------------------------------------- #
# Clasificación de la respuesta
# --------------------------------------------------------------------------- #
def _plain(text: str) -> str:
    folded = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"\s+", " ", folded).strip()


_UNSUBSCRIBE = [
    r"\bde baja\b",
    r"\b(dar|den|denos|denme|darme|darnos|solicito|solicitamos|pido|pedimos|quiero|queremos)\s+(la\s+)?baja\b",
    r"\bno (me|nos) (sigan |)(escriban|envien|manden|contacten|escribas|envies|mandes|contactes)\b",
    r"\bno (me|nos) (vuelvan|vuelva|vuelvas) a (escribir|enviar|mandar|contactar|llamar)\b",
    r"\bdej(en|a) de (escribir|enviar|mandar|contactar)",
    r"\b(eliminen|eliminar|borren|borrar|quiten|quitar|saquen|sacar|retiren|retirar|excluyan|excluir)(me|nos)?\b.{0,40}\b(lista|base|correo|email|e-mail|datos)\b",
    r"\bno (autorizo|autorizamos|doy autorizacion)\b",
    r"\bno (quiero|queremos|deseo|deseamos) recibir\b",
    r"\bspam\b",
    r"\bunsubscribe\b",
    r"\bremove (me|us)\b",
    r"\bstop (emailing|sending|contacting|writing)\b",
    r"\bdo not (email|contact|write)\b",
    r"\bdon'?t (email|contact|write)\b",
    r"\bdescadastr",
    r"\bparem de (enviar|mandar)\b",
]
_NOT_INTERESTED = [
    r"\bno (me|nos|le|les) interesa",
    r"\bno (estoy|estamos|esta|estan) interesad",
    r"\bno (tengo|tenemos) interes",
    r"\bsin interes\b",
    r"\bno,? gracias\b",
    r"\bno (lo |la )?(necesito|necesitamos|requerimos|requiero)\b",
    r"\bya (tenemos|tengo|contamos|cuento|usamos|uso|trabajamos)\b",
    r"\bnot interested\b",
    r"\bno,? thanks?( you)?\b",
    r"\bnao (tenho|temos) interesse\b",
    r"\bnao,? obrigad",
]
_INTERESTED = [
    r"\b(me|nos) interesa",
    r"\binteresad[oa]s?\b",
    r"\b(mas|mayor) info",
    r"\b(enviar|envien|enviame|envienme|mandar|manden|mandame|quisiera|quiero|queremos|me gustaria|nos gustaria|necesito|necesitamos) (la |mas |)(info|informacion)\b",
    r"\bcotiza",
    r"\bprecios?\b",
    r"\bcuanto (cuesta|vale|cobran|sale|es)\b",
    r"\b(costos?|tarifas?|planes)\b",
    r"\bllam(en|enme|ame|arme|arnos|ar)\b",
    r"\b(agendar|agendemos|reunion|demo|demostracion|videollamada)\b",
    r"\b(hablemos|conversemos|contactenme|contactame|escribanme|escribeme)\b",
    r"\binterested\b",
    r"\b(more info|tell me more|pricing|how much|call me|let'?s talk|sounds good)\b",
    r"\b(tenho|temos) interesse\b",
    r"\b(quero saber|quanto custa)\b",
]
_YES_START = re.compile(r"^(si|claro|ok|okay|dale|listo|perfecto|de acuerdo|yes|sure|sim)\b")


def classify(text: str) -> Intent:
    """Intención de lo que escribió la persona (texto ya sin la parte citada)."""
    plain = _plain(text)[:2000]
    if not plain:
        return "other"
    if any(re.search(p, plain) for p in _UNSUBSCRIBE):
        return "unsubscribe"
    if any(re.search(p, plain) for p in _NOT_INTERESTED):
        return "not_interested"
    if any(re.search(p, plain) for p in _INTERESTED) or _YES_START.match(plain):
        return "interested"
    return "other"


def snippet(text: str, limit: int = 280) -> str:
    one_line = re.sub(r"\s+", " ", text or "").strip()
    return one_line if len(one_line) <= limit else one_line[: limit - 1].rstrip() + "…"
