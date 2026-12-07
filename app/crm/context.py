"""Contexto de la petición en curso (IP, User-Agent e id de petición).

Un middleware ASGI lo guarda en una `ContextVar`; así la auditoría y el registro de bajas pueden
anotar desde dónde se hizo cada operación sin pasar `Request` por todas las funciones.
FastAPI copia el contexto a los hilos donde ejecuta las rutas síncronas.
"""

from __future__ import annotations

import re
import uuid
from contextvars import ContextVar
from dataclasses import dataclass

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._\-]{1,64}$")


@dataclass(frozen=True)
class RequestMeta:
    ip: str | None
    user_agent: str | None
    request_id: str
    method: str
    path: str


_current: ContextVar[RequestMeta | None] = ContextVar("publicity_ton_request", default=None)


def current_request() -> RequestMeta | None:
    return _current.get()


def _header(scope, name: bytes) -> str | None:  # type: ignore[no-untyped-def]
    for key, value in scope.get("headers", []):
        if key == name:
            return value.decode("latin-1")
    return None


def client_ip_from_scope(scope) -> str | None:  # type: ignore[no-untyped-def]
    forwarded = _header(scope, b"x-forwarded-for")
    if forwarded:
        first = forwarded.split(",")[0].strip()
        if first:
            return first[:45]
    real_ip = _header(scope, b"x-real-ip")
    if real_ip:
        return real_ip.strip()[:45]
    client = scope.get("client")
    return client[0][:45] if client else None


class RequestContextMiddleware:
    """Guarda los datos de la petición y devuelve la cabecera `X-Request-ID`."""

    def __init__(self, app) -> None:  # type: ignore[no-untyped-def]
        self.app = app

    async def __call__(self, scope, receive, send):  # type: ignore[no-untyped-def]
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        incoming = _header(scope, b"x-request-id")
        request_id = incoming if incoming and _REQUEST_ID_RE.match(incoming) else uuid.uuid4().hex[:16]
        user_agent = _header(scope, b"user-agent")
        meta = RequestMeta(
            ip=client_ip_from_scope(scope),
            user_agent=user_agent[:512] if user_agent else None,
            request_id=request_id,
            method=scope.get("method", ""),
            path=scope.get("path", ""),
        )
        token = _current.set(meta)

        async def send_wrapper(message):  # type: ignore[no-untyped-def]
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                if not any(name.lower() == b"x-request-id" for name, _ in headers):
                    headers.append((b"x-request-id", request_id.encode()))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            _current.reset(token)


class SecurityHeadersMiddleware:
    """Cabeceras de seguridad (las mismas que enviaba el CRM), sin pisar las que ya existan.

    - Todas las respuestas: nosniff, sin Referer y sin incrustar en iframes.
    - Rutas /api: `Cache-Control: no-store` (datos personales; el stream SSE conserva la suya).
    - Rutas del CRM (JSON): CSP `default-src 'none'`. Las páginas públicas de baja definen su propia CSP.
    """

    def __init__(self, app, crm_prefixes: tuple[str, ...] = ()) -> None:  # type: ignore[no-untyped-def]
        self.app = app
        self.crm_prefixes = crm_prefixes

    async def __call__(self, scope, receive, send):  # type: ignore[no-untyped-def]
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path: str = scope.get("path", "")
        is_api = path.startswith("/api")
        is_crm = bool(self.crm_prefixes) and path.startswith(self.crm_prefixes)

        async def send_wrapper(message):  # type: ignore[no-untyped-def]
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                present = {name.lower() for name, _ in headers}
                extra = [
                    (b"x-content-type-options", b"nosniff"),
                    (b"referrer-policy", b"no-referrer"),
                    (b"x-frame-options", b"DENY"),
                ]
                if is_api:
                    extra.append((b"cache-control", b"no-store"))
                if is_crm:
                    extra.append((b"content-security-policy", b"default-src 'none'; frame-ancestors 'none'"))
                headers.extend((name, value) for name, value in extra if name not in present)
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_wrapper)
