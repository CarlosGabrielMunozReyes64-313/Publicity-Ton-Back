"""Envío por SMTP genérico (Google Workspace, Microsoft 365, Zoho, Amazon SES, Mailpit…)."""

from __future__ import annotations

import smtplib
import socket
import ssl
from dataclasses import dataclass
from email.message import EmailMessage


class SendError(Exception):
    """Error al enviar un correo."""


class RecipientRejected(SendError):
    """El servidor rechazó la dirección de forma permanente (5xx): rebote, no se reintenta."""


class SenderFailure(SendError):
    """Fallo del buzón o del servidor (conexión, usuario/contraseña, límite): se reintenta luego."""


@dataclass(frozen=True)
class SmtpConfig:
    host: str
    port: int
    security: str  # starttls | ssl | none
    username: str | None
    password: str | None
    timeout: float = 30.0


def _short(exc: BaseException) -> str:
    text = str(exc)
    if isinstance(exc, smtplib.SMTPResponseException):
        detail = exc.smtp_error.decode(errors="replace") if isinstance(exc.smtp_error, bytes) else str(exc.smtp_error)
        text = f"{exc.smtp_code} {detail}"
    return " ".join(text.split())[:480] or exc.__class__.__name__


def send_message(config: SmtpConfig, message: EmailMessage) -> None:
    """Envía un mensaje. Lanza RecipientRejected o SenderFailure."""
    context = ssl.create_default_context()
    try:
        if config.security == "ssl":
            client: smtplib.SMTP = smtplib.SMTP_SSL(config.host, config.port, timeout=config.timeout, context=context)
        else:
            client = smtplib.SMTP(config.host, config.port, timeout=config.timeout)
        with client:
            client.ehlo()
            if config.security == "starttls":
                client.starttls(context=context)
                client.ehlo()
            if config.username:
                client.login(config.username, config.password or "")
            refused = client.send_message(message)
            if refused:
                code, reason = next(iter(refused.values()))
                text = reason.decode(errors="replace") if isinstance(reason, bytes) else str(reason)
                if 500 <= int(code) < 600:
                    raise RecipientRejected(f"{code} {text}"[:480])
                raise SenderFailure(f"{code} {text}"[:480])
    except smtplib.SMTPRecipientsRefused as exc:
        code, reason = next(iter(exc.recipients.values()), (0, b""))
        text = reason.decode(errors="replace") if isinstance(reason, bytes) else str(reason)
        if 500 <= int(code) < 600:
            raise RecipientRejected(f"{code} {text}"[:480]) from exc
        raise SenderFailure(f"{code} {text}"[:480]) from exc
    except smtplib.SMTPAuthenticationError as exc:
        raise SenderFailure(f"Usuario o contraseña SMTP rechazados: {_short(exc)}") from exc
    except (smtplib.SMTPException, OSError, socket.timeout, ssl.SSLError) as exc:
        if isinstance(exc, SendError):
            raise
        raise SenderFailure(_short(exc)) from exc
