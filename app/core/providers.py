"""Conectores hacia los servicios/agentes de IA usados por el motor interno.

Cada proveedor recibe una tarea (URL + texto limpio + candidatos regex) y debe devolver
contactos en JSON estricto: {"contacts": [{"email": "...", "phone": "..."}]}.

- gemini              -> Google Gemini API (`models/{model}:generateContent`)
- openai_compatible   -> `/chat/completions` (OpenAI, OpenRouter, Groq, Ollama, LM Studio, etc.)
- dify                -> `/chat-messages`, `/completion-messages` o `/workflows/run`
- coze                -> `/v1/workflow/run` (workflow) o `/v3/chat` (bot)
- n8n, make, zapier, botpress -> Webhook genérico (respuesta síncrona o delegación asíncrona)
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.config import settings

SYSTEM_PROMPT = (
    "Eres un extractor de datos de contacto públicos. Analiza el contenido de una página web y devuelve "
    "EXCLUSIVAMENTE un JSON válido con la forma exacta "
    '{"contacts": [{"email": "string o null", "phone": "string o null"}]}. '
    "Reglas: 1) Incluye solo correos electrónicos y números de teléfono que aparezcan explícitamente en el "
    "contenido; nunca inventes ni completes datos. 2) No incluyas nombres, direcciones ni otros campos. "
    "3) Si un correo y un teléfono pertenecen claramente a la misma entidad, agrúpalos en el mismo objeto; "
    "si no, usa objetos separados con el otro campo en null. 4) Descarta correos de ejemplo, de archivos o "
    "de servicios técnicos (sentry, wixpress, noreply de plataformas) y números que no sean teléfonos "
    "(fechas, precios, NIT, códigos, IDs). 5) Escribe los teléfonos con prefijo internacional si aparece. "
    '6) Si no hay contactos devuelve {"contacts": []}. Sin texto adicional ni bloques de código.'
)

RESPONSE_EXAMPLE = {"contacts": [{"email": "info@empresa.com", "phone": "+573001234567"}]}

GEMINI_RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "contacts": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "email": {"type": "STRING", "nullable": True},
                    "phone": {"type": "STRING", "nullable": True},
                },
            },
        }
    },
    "required": ["contacts"],
}

_QUOTA_PATTERNS = re.compile(
    r"quota|rate.?limit|resource_exhausted|too many requests|insufficient|exceeded|api[_ ]?key[_ ]?invalid|"
    r"api key not valid|invalid api key|invalid_api_key|unauthori[sz]ed|billing|credit|permission_denied",
    re.IGNORECASE,
)


# --------------------------------------------------------------------------- #
# Errores y estructuras
# --------------------------------------------------------------------------- #
class ProviderError(Exception):
    """Fallo del servicio (cuenta para el umbral de fallos repetidos)."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class ServiceExhaustedError(ProviderError):
    """Cuota/autenticación agotada (429, 401, 403, 402 o equivalentes) -> rotar de inmediato."""

    def __init__(self, message: str, *, status_code: int | None = None, reason: str = "limite") -> None:
        super().__init__(message, status_code=status_code)
        self.reason = reason


@dataclass
class ServiceSnapshot:
    id: int
    name: str
    service_type: str
    endpoint_url: str | None
    api_key: str | None
    model_name: str | None
    batch_size: int
    priority: int = 0


@dataclass
class ExtractionTask:
    url: str
    title: str
    content: str
    candidate_emails: list[str] = field(default_factory=list)
    candidate_phones: list[str] = field(default_factory=list)
    job_id: str = ""
    batch_id: str = ""
    task_id: str = ""
    is_test: bool = False


@dataclass
class ProviderResult:
    contacts: list[dict[str, Any]]
    delegated: bool = False
    raw_preview: str | None = None
    latency_ms: int = 0


def build_user_prompt(task: ExtractionTask) -> str:
    return (
        f"URL: {task.url}\n"
        f"Título: {task.title or '-'}\n"
        "Candidatos pre-extraídos con regex (pueden contener ruido, valídalos):\n"
        f"- emails: {json.dumps(task.candidate_emails[:50], ensure_ascii=False)}\n"
        f"- teléfonos: {json.dumps(task.candidate_phones[:50], ensure_ascii=False)}\n\n"
        f"Contenido limpio de la página:\n\"\"\"\n{task.content}\n\"\"\"\n\n"
        'Responde solo con JSON: {"contacts": [{"email": ..., "phone": ...}]}'
    )


# --------------------------------------------------------------------------- #
# Utilidades de parseo
# --------------------------------------------------------------------------- #
_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE | re.MULTILINE)
_NESTED_KEYS = (
    "data", "output", "outputs", "result", "results", "answer", "text", "body", "response",
    "message", "content", "json", "payload", "items",
)


def _try_parse_json_text(text: str) -> Any:
    cleaned = _FENCE_RE.sub("", text.strip()).strip()
    if not cleaned:
        return None
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass
    for opener, closer in (("{", "}"), ("[", "]")):
        start = cleaned.find(opener)
        end = cleaned.rfind(closer)
        if start != -1 and end > start:
            try:
                return json.loads(cleaned[start : end + 1])
            except json.JSONDecodeError:
                continue
    return None


def find_contacts(obj: Any, depth: int = 0) -> list[dict[str, Any]] | None:
    """Busca recursivamente una lista de contactos en estructuras heterogéneas.

    Devuelve None si no encuentra nada reconocible (distinto de una lista vacía).
    """
    if depth > 6 or obj is None:
        return None
    if isinstance(obj, str):
        parsed = _try_parse_json_text(obj)
        return find_contacts(parsed, depth + 1) if parsed is not None else None
    if isinstance(obj, list):
        if not obj:
            return []
        if all(isinstance(i, dict) for i in obj) and any(("email" in i or "phone" in i) for i in obj):
            return obj
        merged: list[dict[str, Any]] = []
        found = False
        for item in obj:
            sub = find_contacts(item, depth + 1)
            if sub is not None:
                found = True
                merged.extend(sub)
        return merged if found else None
    if isinstance(obj, dict):
        if "contacts" in obj:
            value = obj["contacts"]
            if isinstance(value, str):
                value = _try_parse_json_text(value)
                if isinstance(value, dict) and "contacts" in value:
                    value = value["contacts"]
            if isinstance(value, list):
                return [v for v in value if isinstance(v, dict)]
            return [] if value in (None, "", {}) else None
        if "email" in obj or "phone" in obj:
            return [obj]
        if "emails" in obj or "phones" in obj:
            emails = obj.get("emails") or []
            phones = obj.get("phones") or []
            return [{"email": e, "phone": None} for e in emails] + [{"email": None, "phone": p} for p in phones]
        for key in _NESTED_KEYS:
            if key in obj:
                sub = find_contacts(obj[key], depth + 1)
                if sub is not None:
                    return sub
    return None


def _preview(value: Any, limit: int = 400) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return text[:limit]


def _raise_for_status(resp: httpx.Response, service_label: str) -> None:
    status = resp.status_code
    if status < 400:
        return
    body = resp.text[:600]
    message = f"{service_label}: HTTP {status} {body[:200]}".strip()
    if status == 429:
        raise ServiceExhaustedError(message, status_code=status, reason="limite_429")
    if status in (401, 403):
        raise ServiceExhaustedError(message, status_code=status, reason="auth_401_403")
    if status == 402 or (status == 400 and _QUOTA_PATTERNS.search(body)):
        raise ServiceExhaustedError(message, status_code=status, reason="cuota_o_clave")
    raise ProviderError(message, status_code=status)


def _json_or_text(resp: httpx.Response) -> Any:
    try:
        return resp.json()
    except ValueError:
        return resp.text


def _join_url(base: str, suffix: str) -> str:
    base = base.rstrip("/")
    return base if base.endswith(suffix) else base + suffix


def _bearer(api_key: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}"} if api_key else {}


# --------------------------------------------------------------------------- #
# Proveedores
# --------------------------------------------------------------------------- #
def gemini_url(service: ServiceSnapshot) -> str:
    model = (service.model_name or settings.gemini_default_model).strip()
    endpoint = (service.endpoint_url or "").strip()
    if endpoint:
        if "{model}" in endpoint:
            return endpoint.replace("{model}", model)
        if endpoint.endswith(":generateContent"):
            return endpoint
        return f"{endpoint.rstrip('/')}/models/{model}:generateContent"
    return f"{settings.gemini_base_url}/models/{model}:generateContent"


async def _call_gemini(client: httpx.AsyncClient, service: ServiceSnapshot, task: ExtractionTask) -> ProviderResult:
    if not service.api_key:
        raise ServiceExhaustedError("Gemini: falta la API key", reason="auth_401_403")
    url = gemini_url(service)
    headers = {"x-goog-api-key": service.api_key, "Content-Type": "application/json"}
    base_body: dict[str, Any] = {
        "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
        "contents": [{"role": "user", "parts": [{"text": build_user_prompt(task)}]}],
    }
    configs = [
        {"responseMimeType": "application/json", "responseSchema": GEMINI_RESPONSE_SCHEMA},
        {"responseMimeType": "application/json"},
    ]
    last_error: ProviderError | None = None
    for gen_config in configs:
        body = {**base_body, "generationConfig": gen_config}
        resp = await client.post(url, headers=headers, json=body)
        try:
            _raise_for_status(resp, "Gemini")
        except ServiceExhaustedError:
            raise
        except ProviderError as exc:
            # Algunos modelos no aceptan responseSchema -> reintenta con configuración mínima
            if resp.status_code == 400:
                last_error = exc
                continue
            raise
        data = resp.json()
        feedback = data.get("promptFeedback") or {}
        if feedback.get("blockReason"):
            raise ProviderError(f"Gemini bloqueó el contenido: {feedback.get('blockReason')}")
        candidates = data.get("candidates") or []
        if not candidates:
            raise ProviderError("Gemini no devolvió candidatos")
        parts = (candidates[0].get("content") or {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
        contacts = find_contacts(text)
        if contacts is None:
            raise ProviderError(f"Gemini devolvió una respuesta sin JSON válido: {text[:160]}")
        return ProviderResult(contacts=contacts, raw_preview=_preview(text))
    raise last_error or ProviderError("Gemini: error desconocido")


async def _call_openai_compatible(
    client: httpx.AsyncClient, service: ServiceSnapshot, task: ExtractionTask
) -> ProviderResult:
    if not service.endpoint_url:
        raise ProviderError("openai_compatible: falta endpoint_url")
    url = _join_url(service.endpoint_url, "/chat/completions")
    headers = {"Content-Type": "application/json", **_bearer(service.api_key)}
    body: dict[str, Any] = {
        "model": service.model_name or "gpt-4o-mini",
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": build_user_prompt(task)},
        ],
        "response_format": {"type": "json_object"},
    }
    resp = await client.post(url, headers=headers, json=body)
    if resp.status_code == 400 and not _QUOTA_PATTERNS.search(resp.text[:600]):
        body.pop("response_format", None)
        resp = await client.post(url, headers=headers, json=body)
    _raise_for_status(resp, "OpenAI-compatible")
    data = _json_or_text(resp)
    text = ""
    if isinstance(data, dict):
        choices = data.get("choices") or []
        if choices:
            message = choices[0].get("message") or {}
            text = message.get("content") or ""
    contacts = find_contacts(text) if text else find_contacts(data)
    if contacts is None:
        raise ProviderError(f"OpenAI-compatible: respuesta sin JSON válido: {_preview(text or data, 160)}")
    return ProviderResult(contacts=contacts, raw_preview=_preview(text or data))


async def _call_dify(client: httpx.AsyncClient, service: ServiceSnapshot, task: ExtractionTask) -> ProviderResult:
    if not service.api_key:
        raise ServiceExhaustedError("Dify: falta la API key de la app", reason="auth_401_403")
    base = (service.endpoint_url or settings.dify_default_url).rstrip("/")
    headers = {"Content-Type": "application/json", **_bearer(service.api_key)}
    prompt = build_user_prompt(task)
    inputs = {
        "url": task.url,
        "title": task.title,
        "content": task.content,
        "candidates": json.dumps(
            {"emails": task.candidate_emails, "phones": task.candidate_phones}, ensure_ascii=False
        ),
        "instructions": SYSTEM_PROMPT,
    }
    user = f"publicity-ton-{task.job_id or 'job'}"
    if base.endswith("/workflows/run"):
        body = {"inputs": inputs, "response_mode": "blocking", "user": user}
        url = base
    elif base.endswith("/completion-messages"):
        body = {"inputs": {**inputs, "query": prompt}, "response_mode": "blocking", "user": user}
        url = base
    else:
        url = _join_url(base, "/chat-messages")
        body = {
            "inputs": {},
            "query": f"{SYSTEM_PROMPT}\n\n{prompt}",
            "response_mode": "blocking",
            "user": user,
        }
    resp = await client.post(url, headers=headers, json=body)
    _raise_for_status(resp, "Dify")
    data = _json_or_text(resp)
    payload: Any = data
    if isinstance(data, dict):
        if "answer" in data:
            payload = data["answer"]
        elif isinstance(data.get("data"), dict):
            inner = data["data"]
            if inner.get("status") == "failed":
                raise ProviderError(f"Dify workflow falló: {inner.get('error')}")
            payload = inner.get("outputs", inner)
    contacts = find_contacts(payload)
    if contacts is None:
        raise ProviderError(f"Dify: respuesta sin JSON de contactos: {_preview(payload, 160)}")
    return ProviderResult(contacts=contacts, raw_preview=_preview(payload))


_COZE_EXHAUSTED_CODES = {4100, 4101, 4013, 4019, 4020, 4028}


def _coze_check(data: Any) -> None:
    if isinstance(data, dict) and data.get("code") not in (None, 0):
        code = data.get("code")
        msg = f"Coze: código {code} {data.get('msg', '')}".strip()
        if code in _COZE_EXHAUSTED_CODES or _QUOTA_PATTERNS.search(str(data.get("msg", ""))):
            raise ServiceExhaustedError(msg, reason="cuota_o_clave")
        raise ProviderError(msg)


async def _call_coze(client: httpx.AsyncClient, service: ServiceSnapshot, task: ExtractionTask) -> ProviderResult:
    if not service.api_key:
        raise ServiceExhaustedError("Coze: falta el token de acceso", reason="auth_401_403")
    if not service.model_name:
        raise ProviderError("Coze: indica el workflow_id o bot_id en 'model_name'")
    endpoint = (service.endpoint_url or settings.coze_default_url).rstrip("/")
    headers = {"Content-Type": "application/json", **_bearer(service.api_key)}

    if "/v3/chat" in endpoint:
        base = endpoint.split("/v3/chat")[0]
        user_id = f"publicity-ton-{task.job_id or 'job'}"
        body = {
            "bot_id": service.model_name,
            "user_id": user_id,
            "stream": False,
            "auto_save_history": True,
            "additional_messages": [
                {"role": "user", "content": f"{SYSTEM_PROMPT}\n\n{build_user_prompt(task)}", "content_type": "text"}
            ],
        }
        resp = await client.post(f"{base}/v3/chat", headers=headers, json=body)
        _raise_for_status(resp, "Coze")
        data = _json_or_text(resp)
        _coze_check(data)
        chat = (data or {}).get("data") or {}
        chat_id, conversation_id = chat.get("id"), chat.get("conversation_id")
        if not chat_id or not conversation_id:
            raise ProviderError("Coze: respuesta de chat incompleta")
        deadline = time.monotonic() + settings.ai_timeout_seconds
        status = chat.get("status")
        while status not in ("completed", "failed", "requires_action", "canceled"):
            if time.monotonic() > deadline:
                raise ProviderError("Coze: tiempo de espera agotado esperando la respuesta del bot")
            await asyncio.sleep(1.5)
            r = await client.get(
                f"{base}/v3/chat/retrieve",
                headers=headers,
                params={"conversation_id": conversation_id, "chat_id": chat_id},
            )
            _raise_for_status(r, "Coze")
            rd = _json_or_text(r)
            _coze_check(rd)
            status = ((rd or {}).get("data") or {}).get("status")
        if status != "completed":
            raise ProviderError(f"Coze: el chat terminó con estado '{status}'")
        r = await client.get(
            f"{base}/v3/chat/message/list",
            headers=headers,
            params={"conversation_id": conversation_id, "chat_id": chat_id},
        )
        _raise_for_status(r, "Coze")
        md = _json_or_text(r)
        _coze_check(md)
        messages = (md or {}).get("data") or []
        answer = "\n".join(m.get("content", "") for m in messages if m.get("type") == "answer")
        contacts = find_contacts(answer)
        if contacts is None:
            raise ProviderError(f"Coze: respuesta sin JSON de contactos: {answer[:160]}")
        return ProviderResult(contacts=contacts, raw_preview=_preview(answer))

    # Modo workflow (por defecto)
    body = {
        "workflow_id": service.model_name,
        "parameters": {
            "url": task.url,
            "title": task.title,
            "content": task.content,
            "candidates": json.dumps(
                {"emails": task.candidate_emails, "phones": task.candidate_phones}, ensure_ascii=False
            ),
            "instructions": SYSTEM_PROMPT,
        },
    }
    resp = await client.post(endpoint, headers=headers, json=body)
    _raise_for_status(resp, "Coze")
    data = _json_or_text(resp)
    _coze_check(data)
    payload = data.get("data") if isinstance(data, dict) else data
    contacts = find_contacts(payload)
    if contacts is None:
        raise ProviderError(f"Coze: el workflow no devolvió contactos: {_preview(payload, 160)}")
    return ProviderResult(contacts=contacts, raw_preview=_preview(payload))


async def _call_generic_webhook(
    client: httpx.AsyncClient, service: ServiceSnapshot, task: ExtractionTask
) -> ProviderResult:
    """n8n, Make, Zapier y Botpress: POST JSON a un webhook del flujo.

    - Respuesta síncrona con `contacts` -> se guardan de inmediato.
    - Respuesta 2xx sin `contacts` (ej. Zapier Catch Hook) -> tarea delegada; el flujo debe
      devolver los contactos a POST /api/webhook/ingest con su `service_origin`.
    """
    if not service.endpoint_url:
        raise ProviderError(f"{service.service_type}: falta endpoint_url (URL del webhook)")
    headers = {"Content-Type": "application/json", **_bearer(service.api_key)}
    if service.api_key:
        headers["X-API-Key"] = service.api_key
    callback_url = (settings.public_base_url or "") + "/api/webhook/ingest"
    body = {
        "task_id": task.task_id,
        "test": task.is_test,
        "job_id": task.job_id,
        "batch_id": task.batch_id,
        "url": task.url,
        "title": task.title,
        "content": task.content,
        "candidates": {"emails": task.candidate_emails, "phones": task.candidate_phones},
        "instructions": SYSTEM_PROMPT,
        "response_format": RESPONSE_EXAMPLE,
        "model": service.model_name,
        "callback": {
            "url": callback_url,
            "method": "POST",
            "header": "X-API-Key",
            "service_origin": service.service_type,
            "batch_id": task.batch_id,
            "source_url": task.url,
        },
    }
    resp = await client.post(service.endpoint_url, headers=headers, json=body)
    _raise_for_status(resp, service.service_type)
    data = _json_or_text(resp)
    contacts = find_contacts(data)
    if contacts is None:
        return ProviderResult(contacts=[], delegated=True, raw_preview=_preview(data))
    return ProviderResult(contacts=contacts, raw_preview=_preview(data))


_DISPATCH = {
    "gemini": _call_gemini,
    "openai_compatible": _call_openai_compatible,
    "dify": _call_dify,
    "coze": _call_coze,
    "n8n": _call_generic_webhook,
    "make": _call_generic_webhook,
    "zapier": _call_generic_webhook,
    "botpress": _call_generic_webhook,
}


async def run_provider(client: httpx.AsyncClient, service: ServiceSnapshot, task: ExtractionTask) -> ProviderResult:
    handler = _DISPATCH.get(service.service_type)
    if handler is None:
        raise ProviderError(f"Tipo de servicio no soportado: {service.service_type}")
    started = time.perf_counter()
    try:
        result = await handler(client, service, task)
    except ProviderError:
        raise
    except httpx.TimeoutException as exc:
        raise ProviderError(f"{service.service_type}: tiempo de espera agotado") from exc
    except httpx.HTTPError as exc:
        raise ProviderError(f"{service.service_type}: error de red ({exc.__class__.__name__})") from exc
    except (ValueError, KeyError, TypeError) as exc:
        raise ProviderError(f"{service.service_type}: respuesta inesperada ({exc})") from exc
    result.latency_ms = int((time.perf_counter() - started) * 1000)
    return result


def build_ai_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=httpx.Timeout(settings.ai_timeout_seconds, connect=15.0),
        limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
        follow_redirects=True,
    )
