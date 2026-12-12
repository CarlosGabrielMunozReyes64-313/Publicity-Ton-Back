"""Enlaces firmados de los botones de los correos (sin estado en la base hasta que se confirman)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json

from app.config import get_optout_token_secret


def _key() -> bytes:
    return hashlib.sha256(b"publicity-ton-mail-buttons:" + get_optout_token_secret()).digest()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def make_button_token(enrollment_id: int, step_key: str, button_key: str) -> str:
    """`enrollment_id = 0` marca un correo de prueba (el botón no cambia nada)."""
    body = _b64(json.dumps({"n": enrollment_id, "s": step_key, "b": button_key}, separators=(",", ":")).encode())
    signature = _b64(hmac.new(_key(), body.encode(), hashlib.sha256).digest()[:18])
    return f"{body}.{signature}"


def read_button_token(token: str) -> tuple[int, str, str] | None:
    try:
        body, signature = token.strip().split(".", 1)
        expected = _b64(hmac.new(_key(), body.encode(), hashlib.sha256).digest()[:18])
        if not hmac.compare_digest(signature, expected):
            return None
        data = json.loads(_unb64(body))
        enrollment_id, step_key, button_key = int(data["n"]), str(data["s"]), str(data["b"])
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        return None
    return enrollment_id, step_key, button_key
