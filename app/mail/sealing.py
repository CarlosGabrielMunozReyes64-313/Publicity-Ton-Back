"""Guarda las contraseñas SMTP cifradas en la base (nunca se devuelven por la API).

Cifrado autenticado solo con la biblioteca estándar: flujo HMAC-SHA256 en modo contador con
nonce aleatorio + etiqueta HMAC (encrypt-then-MAC). La clave sale de `MAIL_SECRET` o, si no
está, del secreto de los enlaces de baja. Si la clave cambia, la contraseña deja de abrirse y
el panel pide escribirla de nuevo.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets

from app.config import get_optout_token_secret

_PREFIX = "v1:"


def _keys() -> tuple[bytes, bytes]:
    base = os.getenv("MAIL_SECRET", "").encode() or get_optout_token_secret()
    root = hashlib.sha256(b"publicity-ton-mail-sealing:" + base).digest()
    return (
        hmac.new(root, b"enc", hashlib.sha256).digest(),
        hmac.new(root, b"mac", hashlib.sha256).digest(),
    )


def _stream(key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        out += hmac.new(key, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest()
        counter += 1
    return bytes(out[:length])


def seal(plain: str) -> str:
    enc_key, mac_key = _keys()
    nonce = secrets.token_bytes(16)
    data = plain.encode()
    cipher = bytes(a ^ b for a, b in zip(data, _stream(enc_key, nonce, len(data))))
    tag = hmac.new(mac_key, nonce + cipher, hashlib.sha256).digest()
    return _PREFIX + base64.urlsafe_b64encode(nonce + tag + cipher).decode()


def unseal(sealed: str | None) -> str | None:
    """Devuelve la contraseña o None si no hay o no se puede abrir (clave distinta)."""
    if not sealed:
        return None
    if not sealed.startswith(_PREFIX):
        return sealed  # texto plano (no debería ocurrir)
    try:
        raw = base64.urlsafe_b64decode(sealed[len(_PREFIX):])
    except (ValueError, TypeError):
        return None
    nonce, tag, cipher = raw[:16], raw[16:48], raw[48:]
    enc_key, mac_key = _keys()
    if not hmac.compare_digest(tag, hmac.new(mac_key, nonce + cipher, hashlib.sha256).digest()):
        return None
    return bytes(a ^ b for a, b in zip(cipher, _stream(enc_key, nonce, len(cipher)))).decode()
