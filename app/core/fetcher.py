"""Descarga de HTML público con httpx (límite de tamaño, robots.txt y bloqueo de redes privadas)."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from dataclasses import dataclass
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

import httpx

from app.config import settings
from app.core.extractor import PageData, parse_html

ROBOTS_AGENT = "PublicityTonBot"


class BlockedHostError(Exception):
    pass


@dataclass
class FetchResult:
    ok: bool
    url: str
    page: PageData | None = None
    status_code: int | None = None
    error: str | None = None


async def _ensure_public_host(host: str | None) -> None:
    if not host:
        raise BlockedHostError("URL sin host")
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
        addresses = [ip]
    except ValueError:
        loop = asyncio.get_running_loop()
        try:
            infos = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise BlockedHostError(f"No se pudo resolver el dominio ({exc.strerror or exc})") from exc
        addresses = [ipaddress.ip_address(info[4][0]) for info in infos]
    for ip in addresses:
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            raise BlockedHostError(f"Host bloqueado por apuntar a una red privada ({ip})")


def build_fetch_client(block_private: bool | None = None) -> httpx.AsyncClient:
    block = settings.block_private_networks if block_private is None else block_private

    async def _guard(request: httpx.Request) -> None:
        if block:
            await _ensure_public_host(request.url.host)

    return httpx.AsyncClient(
        follow_redirects=True,
        max_redirects=5,
        timeout=httpx.Timeout(settings.fetch_timeout_seconds, connect=min(8.0, settings.fetch_timeout_seconds)),
        headers={
            "User-Agent": settings.user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,text/plain;q=0.8,*/*;q=0.5",
            "Accept-Language": "es,en;q=0.8",
        },
        limits=httpx.Limits(max_connections=60, max_keepalive_connections=20),
        event_hooks={"request": [_guard]},
    )


class PageFetcher:
    def __init__(self, client: httpx.AsyncClient, respect_robots: bool = True) -> None:
        self.client = client
        self.respect_robots = respect_robots
        self._robots: dict[str, RobotFileParser | None] = {}
        self._robots_locks: dict[str, asyncio.Lock] = {}

    async def _robots_for(self, url: str) -> RobotFileParser | None:
        parsed = urlparse(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        if origin in self._robots:
            return self._robots[origin]
        lock = self._robots_locks.setdefault(origin, asyncio.Lock())
        async with lock:
            if origin in self._robots:
                return self._robots[origin]
            parser: RobotFileParser | None = None
            try:
                resp = await self.client.get(f"{origin}/robots.txt", timeout=8.0)
                if resp.status_code in (401, 403):
                    parser = RobotFileParser()
                    parser.disallow_all = True
                elif resp.status_code == 200:
                    parser = RobotFileParser()
                    parser.parse(resp.text[:500_000].splitlines())
            except (httpx.HTTPError, BlockedHostError):
                parser = None  # Sin robots.txt accesible: se permite
            self._robots[origin] = parser
            return parser

    async def fetch(self, url: str) -> FetchResult:
        try:
            if self.respect_robots:
                robots = await self._robots_for(url)
                if robots is not None and not robots.can_fetch(ROBOTS_AGENT, url):
                    return FetchResult(ok=False, url=url, error="Bloqueado por robots.txt")

            async with self.client.stream("GET", url) as resp:
                if resp.status_code >= 400:
                    return FetchResult(ok=False, url=url, status_code=resp.status_code, error=f"HTTP {resp.status_code}")
                ctype = resp.headers.get("content-type", "").lower()
                if ctype and not any(t in ctype for t in ("html", "xml", "text/plain")):
                    return FetchResult(
                        ok=False, url=url, status_code=resp.status_code, error=f"Contenido no HTML ({ctype.split(';')[0]})"
                    )
                chunks: list[bytes] = []
                size = 0
                async for chunk in resp.aiter_bytes():
                    chunks.append(chunk)
                    size += len(chunk)
                    if size >= settings.max_html_bytes:
                        break
                raw = b"".join(chunks)[: settings.max_html_bytes]
                encoding = resp.charset_encoding
                final_url = str(resp.url)
                status = resp.status_code

            page = await asyncio.to_thread(parse_html, raw, encoding, url, final_url)
            return FetchResult(ok=True, url=url, page=page, status_code=status)
        except BlockedHostError as exc:
            return FetchResult(ok=False, url=url, error=str(exc))
        except httpx.TimeoutException:
            return FetchResult(ok=False, url=url, error="Tiempo de espera agotado al descargar")
        except httpx.TooManyRedirects:
            return FetchResult(ok=False, url=url, error="Demasiadas redirecciones")
        except httpx.HTTPError as exc:
            return FetchResult(ok=False, url=url, error=f"Error de red: {exc.__class__.__name__}")
        except Exception as exc:  # pragma: no cover - defensivo
            return FetchResult(ok=False, url=url, error=f"Error inesperado: {exc}")
