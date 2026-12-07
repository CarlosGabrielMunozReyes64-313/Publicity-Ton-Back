"""Firma HMAC del webhook de bajas (igual que `signWebhookBody` / `verifyWebhookSignature` del CRM).

Cabecera:  X-Signature: t=<unix>,v1=<hex(HMAC_SHA256(secreto, "<t>.<cuerpo exacto>"))>

Se rechazan firmas inválidas o con más de SUPPRESSION_WEBHOOK_TOLERANCE_SECONDS (300 s) de
diferencia (anti-reenvío). Ejemplo para n8n (nodo Code, JavaScript):

    const crypto = require('crypto');
    const body = JSON.stringify($json);
    const t = Math.floor(Date.now() / 1000);
    const v1 = crypto.createHmac('sha256', SECRETO).update(`${t}.${body}`).digest('hex');
    return { body, signature: `t=${t},v1=${v1}` };
"""

from __future__ import annotations

import hashlib
import hmac
import time


def sign_webhook_body(raw_body: bytes | str, secret: str, timestamp: int | None = None) -> str:
    stamp = int(time.time()) if timestamp is None else int(timestamp)
    body = raw_body.encode() if isinstance(raw_body, str) else raw_body
    digest = hmac.new(secret.encode(), f"{stamp}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={stamp},v1={digest}"


def verify_webhook_signature(
    raw_body: bytes | str,
    header: str | None,
    secret: str,
    *,
    tolerance_seconds: int = 300,
    now: int | None = None,
) -> bool:
    if not header or not secret:
        return False
    parts: dict[str, str] = {}
    for piece in header.split(","):
        key, _, value = piece.strip().partition("=")
        if key and value:
            parts.setdefault(key, value)
    try:
        stamp = int(parts.get("t", ""))
    except ValueError:
        return False
    current = int(time.time()) if now is None else int(now)
    given = parts.get("v1")
    if not given or abs(current - stamp) > tolerance_seconds:
        return False
    body = raw_body.encode() if isinstance(raw_body, str) else raw_body
    expected = hmac.new(secret.encode(), f"{stamp}.".encode() + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, given.strip().lower())
