# Publicity-Ton-Back

API en **FastAPI + SQLAlchemy + SQLite** para recolectar, limpiar y almacenar de forma privada información de contacto **pública** (solo correos electrónicos y teléfonos) en una **base de datos común** (`contacts_storage.db`).

Dos fuentes alimentan la misma base:

1. **Motor interno de scraping con rotación de 10 en 10** (`ScraperOrchestrator`): carga listas de URLs desde la UI y las procesa en lotes de 10 tareas concurrentes por servicio/agente (Gemini, n8n, Dify, Make, Zapier, Coze, Botpress u OpenAI-compatible), con rotación automática ante `429`, `401/403` o fallos repetidos.
2. **Webhook receptor** `POST /api/webhook/ingest` (cabecera `X-API-Key`) para agentes externos: **n8n, Dify, Make, Zapier, Coze, Botpress y Gemini**.

Incluye el **módulo CRM integrado** (`app/crm/`, rutas `/api/crm/*`). Antes era el microservicio
Node/Prisma *Publicity-Ton-CRM*. Aporta usuarios con aprobación de admin, contactos empresariales
y la lista de supresión (*opt-out*) con sus tres modos de baja. También añade elegibilidad
publicitaria y una bitácora de auditoría.
**Las dos fuentes de arriba consultan la lista de exclusión**: no guardan correos ni teléfonos que
pidieron no ser contactados, ni datos de empresas que se dieron de baja por NIT.
Guía completa: [`docs/CRM.md`](docs/CRM.md).

---

## Puesta en marcha

```bash
cd Publicity-Ton-Back
python -m venv .venv
# Windows:   .venv\Scripts\activate
# Mac/Linux: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env          # opcional: ajusta variables
fastapi dev app/main.py       # o: uvicorn app.main:app --reload --port 8000
```

- API: http://127.0.0.1:8000
- Documentación interactiva: http://127.0.0.1:8000/docs
- Las tablas se crean automáticamente al iniciar.
- Si no defines `WEBHOOK_API_KEY`, se genera una clave y se guarda en `.webhook_api_key` (visible en la pestaña **Webhook** del frontend).
- Ejecuta **un solo proceso/worker** (el orquestador mantiene el estado del trabajo en memoria).

Pruebas:

```bash
pip install -r requirements-dev.txt
pytest -q
```

---

## Estructura

```
Publicity-Ton-Back/
├── app/
│   ├── main.py              # App FastAPI, CORS, lifespan (auto-creación de tablas)
│   ├── config.py            # Variables de entorno y clave del webhook
│   ├── constants.py         # Orígenes y tipos de servicio (incluye gemini)
│   ├── cli.py               # python -m app.cli db-init | db-status | create-admin | check-optout
│   ├── database.py          # Dos conexiones: principal (DATABASE_URL) y exclusión (OPTOUT_DATABASE_URL)
│   ├── models.py            # contacts, agent_services, app_users, company_contacts
│   ├── models_optout.py     # optout.excluded_contacts (lista de exclusión, base declarativa propia)
│   ├── security.py          # X-API-Key (webhook), X-Admin-Key opcional y sesiones de usuario (Bearer)
│   ├── crm/                 # Módulo CRM integrado (antes microservicio Node/Prisma)
│   │   ├── context.py       # IP, User-Agent y X-Request-ID de la petición + cabeceras de seguridad
│   │   ├── audit.py         # Bitácora audit_events (solo inserción) + logs "audit"
│   │   ├── suppression.py   # Índice de exclusión: correo, teléfono y dominio de empresas dadas de baja por NIT
│   │   ├── guard.py         # Filtro que usan el webhook de ingesta y el scraper (falla cerrada)
│   │   ├── flags.py         # Marca/desmarca/borra contactos recolectados que están excluidos
│   │   ├── marketing.py     # getMarketingEligibility / canSendMarketingEmail / filterSendableEmails
│   │   ├── signatures.py    # Firma HMAC del webhook de bajas (X-Signature)
│   │   ├── compat.py        # Formato JSON del antiguo CRM (camelCase, roles en mayúsculas)
│   │   ├── errors.py        # Errores {"error": {...}} en las rutas del CRM
│   │   ├── migrate.py       # crm-import: trae los datos de una base del antiguo CRM
│   │   └── routers/         # /api/crm/* + alias /api/suppressions/*, /api/admin/users/*
│   ├── core/
│   │   ├── normalizer.py    # Normalización de correos, teléfonos y URLs
│   │   ├── extractor.py     # BeautifulSoup4 + regex (mailto, tel, wa.me, Cloudflare, ofuscados)
│   │   ├── fetcher.py       # Descarga httpx (límite de tamaño, robots.txt, bloqueo de redes privadas)
│   │   ├── providers.py     # Conectores: gemini, openai_compatible, dify, coze, n8n, make, zapier, botpress
│   │   ├── orchestrator.py  # ScraperOrchestrator: cola + lotes de 10 + rotación/fallback
│   │   ├── storage.py       # Guardado con deduplicación estricta
│   │   ├── quota.py         # Cuotas diarias (reinicio manual y automático)
│   │   ├── logbus.py        # Buffer de logs en memoria + reparto SSE (terminal en tiempo real)
│   │   ├── accounts.py      # Aprobación, roles y protección del último admin
│   │   ├── passwords.py     # Argon2id y política de contraseñas
│   │   ├── tokens.py        # JWT de sesión y enlaces de baja firmados
│   │   ├── nit.py           # NIT colombiano: limpieza y dígito de verificación DIAN
│   │   ├── optout.py        # is_email_excluded, registro, importación y propagación
│   │   ├── ratelimit.py     # Límite de intentos de login/registro
│   │   └── errors.py        # Errores con código estable
│   ├── routers/
│   │   ├── items.py         # Endpoints /items originales (se mantienen)
│   │   ├── meta.py          # /api/health, /api/meta
│   │   ├── stats.py         # /api/stats
│   │   ├── contacts.py      # /api/contacts, /api/contacts/export
│   │   ├── scrape.py        # /api/scrape/start|status|stop
│   │   ├── webhook.py       # /api/webhook/ingest|info|rotate-key|schema|openapi.json
│   │   ├── services.py      # CRUD /api/services
│   │   ├── logs.py          # /api/logs (polling), /api/logs/stream (SSE), DELETE /api/logs
│   │   ├── auth.py          # /api/auth/register|login|me|change-password|bootstrap-admin
│   │   ├── users.py         # /api/users (solo admin): aprobar, desactivar, roles
│   │   ├── company_contacts.py  # CRUD /api/company-contacts
│   │   └── optout.py        # /api/optout: registro, check, import, webhook, enlace de baja
│   └── schemas/             # Modelos Pydantic v2
├── sql/postgres_schema.sql  # Esquema PostgreSQL idempotente (tablas, índices, triggers, reglas del CRM)
├── docs/POSTGRES_RAILWAY.md # Arquitectura y despliegue en Railway (configuración exacta del proyecto)
├── docs/CRM.md              # Módulo CRM integrado: datos, cumplimiento, rutas, migración
├── tests/                   # pytest (SQLite o PostgreSQL con TEST_DATABASE_URL)
├── Procfile                 # Comando de arranque para Railpack (Railway)
├── .python-version          # Python 3.13
├── requirements.txt
├── requirements-dev.txt
└── .env.example
```

---

## Base de datos común

### Tabla `contacts`

| Campo | Descripción |
|---|---|
| `id` | Clave primaria |
| `email` | Indexado, normalizado en minúsculas |
| `phone` | Indexado, formato limpio: `+` opcional + 7–15 dígitos (`+573001234567`) |
| `source_url` | URL donde se encontró |
| `service_origin` | `n8n`, `dify`, `make`, `zapier`, `coze`, `botpress`, `gemini`, `custom_agent`, `internal_scraper` |
| `batch_id` | Lote de origen |
| `extracted_by` | Solo motor interno: servicio que validó el dato (`gemini`, `n8n`, …, `regex`) |
| `created_at` | Fecha UTC |
| `country` | País ISO-2 (`CO`, `MX`, `ES`…; `HISP` = hispano sin identificar) |
| `sector` | Sector del negocio (`ferreterias`, `restaurantes`, `droguerias`…) |
| `prospect_level` | Nivel del perfil Parze (`A`, `B`, `C`) cuando lo envía el agente local |
| `class_source` | `profile` (perfil del agente local), `inferred` (deducido), `none` (sin datos) |

**Deduplicación estricta** (en webhook y motor interno):

- `email` + `phone` → se omite si ya existe esa misma combinación.
- Solo `email` → se omite si el correo ya existe en cualquier registro.
- Solo `phone` → se omite si el teléfono ya existe en cualquier registro.
- Además, un índice único `coalesce(email,'') + coalesce(phone,'')` protege a nivel de SQLite.

Cada ingesta devuelve `saved` (nuevos) e `ignored_duplicates` (omitidos).

### Clasificación por país y sector (`app/core/classify.py`)

Cada contacto se clasifica al guardarse:

1. **Perfil del agente local**: si el lote es `parze-<nivel>-<país>-<sector>` (p. ej. `parze-A-MX-ferreterias`), se toma tal cual (`class_source = profile`).
2. **Deducción** (`class_source = inferred`): país por el dominio de la página o del correo (`.co`, `.com.mx`, `.es`…) y por el prefijo del teléfono (`+57`, `+52`…); sector por las palabras del dominio, del correo y de la ruta. En el motor de scraping, además, por el título y el texto de la página.
3. Si no hay pistas: «Sin clasificar» (`class_source = none`).

Los contactos anteriores se clasifican solos en segundo plano al arrancar el servidor (`CLASSIFY_BACKFILL_ON_STARTUP`), o a mano con `python -m app.cli classify-contacts` (`--all` vuelve a clasificar todos). `GET /api/contacts` y `GET /api/contacts/export` aceptan `country`, `sector` y `level` (`unknown` = sin clasificar), y `GET /api/stats` devuelve `by_country` y `by_sector`.

### Rutas de envío de correos (`app/mail/`)

Pestaña **Envíos** del panel. Cada **ruta** apunta a un sector, unos países y unos niveles, con sus
buzones (SMTP), su horario y sus **pasos**. Cada paso es un correo con hasta 3 botones; cada botón
lleva a otro paso o termina la ruta, y cada paso puede decir «si no hace clic en N días → paso X».

- **Orden**: nivel A → B → C → D → sin nivel y, dentro de cada nivel, del contacto más antiguo al más nuevo.
- **Ritmo**: cada buzón envía como máximo su límite diario (últimas 24 h) con una pausa entre correos.
  Los seguimientos (clics y «si no responde») van antes que los contactos nuevos.
- **Un correo, una ruta**: cada dirección entra una sola vez (`mail_enrollments.email` único).
- **Bajas**: cada correo lleva `List-Unsubscribe` + `List-Unsubscribe-Post` (baja en un clic) y un
  enlace de baja en el pie, con la dirección física de la ruta. Antes de cada envío se consulta la
  lista de exclusión. Los clientes (`cliente`, `red`) nunca reciben prospección.
- **Botones**: `GET /api/mail/r/{token}` muestra «Confirmar» y el `POST` registra la respuesta (los
  antivirus que solo abren enlaces no cuentan como clic).
- **Rebotes**: un rechazo 5xx del servidor marca el contacto como rebotado. Tres fallos seguidos de un
  buzón lo ponen en pausa 30 min.
- **Lector de la bandeja** (`app/mail/inbox.py` + `app/mail/replies.py`): cada `MAIL_IMAP_POLL_SECONDS`
  lee por IMAP la bandeja de los buzones con «Leer respuestas» activo (mismo usuario y contraseña del
  SMTP; abre la carpeta en solo lectura y no marca nada como leído), aunque el envío esté apagado:
  - **Respuesta de una persona** → la ruta se detiene (no recibe el reenvío) y queda marcada como
    interesado, no interesado u otra respuesta. Se empareja por `In-Reply-To`/`References` (aunque
    conteste otra persona de la empresa) o por el remitente. Solo se clasifica lo que la persona
    escribió: se quita el correo original citado.
  - **Pide que no le escriban** («denme de baja», «no me escriban más», «unsubscribe»…) → además se
    registra en la lista de exclusión.
  - **Respuesta automática** (fuera de la oficina, boletines) → se anota y la ruta sigue.
  - **Rebote** que llega como aviso a la bandeja (lo normal con Google Workspace) → rebotado.
  - Para que vea las respuestas, deja **«Responder a» vacío** (o igual al remitente): si las respuestas
    van a otro buzón, el panel avisa. Microsoft 365 no permite IMAP con contraseña; con Google
    Workspace usa la misma contraseña de aplicación del SMTP.
- **Freno por rebotes**: si un buzón supera `MAIL_MAX_BOUNCE_RATE` (5 %) de rebotes en 24 h, con al menos
  `MAIL_BOUNCE_MIN_SAMPLE` envíos, se pausa 24 h. Guardar el buzón en el panel lo reanuda.
- **Botón con enlace**: un botón puede llevar a una página o calendario propio (`url`). Abrir el
  enlace muestra «Te llevamos a …» (los antivirus no cuentan como clic); al pulsar «Continuar» se
  registra el clic, se aplica su rama y se redirige con `?ref=<código>&utm_source=email&utm_medium=correo&utm_campaign=ruta-<id>`.
- **Idioma de la ruta** (`language`: `es` o `en`): lo que añade el sistema sale en ese idioma. Eso
  incluye el pie y el enlace de baja (`&lang=en`), la página de baja y las de los botones, el mensaje ya
  escrito de WhatsApp, `{{pais}}` y `{{sector}}`. En los chats que vienen de esa ruta también salen en
  ese idioma la bienvenida (`welcome_text_en`), «YES» y «STOP». Si alguien escribe sin código, el
  idioma se adivina: en Telegram por el idioma de la app y en WhatsApp por el texto. El texto de los
  pasos lo escribe cada ruta en su idioma.
- **Hostinger**: SMTP `smtp.hostinger.com:465` (SSL) e IMAP `imap.hostinger.com:993` con la misma
  contraseña del buzón; el plan Business Starter permite 1.000 envíos diarios por buzón.
- **Validación MX**: antes del primer correo se comprueba que el dominio recibe correo (`MAIL_VERIFY_MX`).
  Si no existe o no tiene servidor de correo, el contacto queda como rebotado sin enviarle nada (no cuenta
  para el freno). Si el DNS no responde, se envía igual.
- **Varios contenedores**: un cerrojo de Postgres (`pg_try_advisory_lock`) evita envíos dobles durante un despliegue.

API (`X-Admin-Key` o rol admin/operator): `GET|PUT /api/mail/status`, `/api/mail/senders` (+ `/{id}/test`,
`/{id}/imap-test`), `POST /api/mail/inbox/poll`,
`/api/mail/routes` (+ `/{id}/preview`, `/{id}/test`, `/{id}/stats`), `GET /api/mail/events`,
`GET /api/mail/enrollments` (+ `/export` en CSV, `/{id}/mark`).

### Chats de WhatsApp y Telegram (`app/chat/`)

Nunca se escribe primero a un número recolectado: la persona inicia la conversación desde los
enlaces del correo y, a partir de ahí, se le contesta.

- **Enlaces con código**: si la ruta tiene «Botones de chat» (por defecto sí) y están configurados
  `WHATSAPP_NUMBER` o `TELEGRAM_BOT_USERNAME`, cada correo lleva «¿Prefieres escribirnos por chat?»
  con `wa.me/<número>?text=…(código PZ-…)` y `t.me/<bot>?start=PZ-…`. La página de gracias de un botón
  «Interesado» también los muestra. El código va firmado (`app/chat/codes.py`).
- **Recepción**: `POST /api/chat/whatsapp/webhook` (Cloud API, firma `X-Hub-Signature-256` con
  `WHATSAPP_APP_SECRET`; verificación `GET` con `WHATSAPP_VERIFY_TOKEN`) y
  `POST /api/chat/telegram/webhook` (cabecera `X-Telegram-Bot-Api-Secret-Token`). Con el código (o, si
  no lo hay, con el teléfono de los contactos) se vincula a su ruta de correo: la ruta se detiene y
  queda como interesado (evento `chat`).
- **Bienvenida automática** al primer mensaje (editable en el panel) que pregunta si quiere más
  mensajes. «SÍ» → aceptó. «BAJA»/«STOP»/«no me escriban» → no se le escribe más y, si se conoce su
  correo, entra en la lista de exclusión con su teléfono.
- **Responder** (`POST /api/chat/contacts/{id}/send`): libre dentro de las 24 h desde su último mensaje.
  Fuera de ellas exige que haya aceptado, el horario de la Ley 2300 (L-V 7–19, sáb 8–15, sin domingos;
  los festivos no se calculan) y, en WhatsApp, una plantilla aprobada por Meta.
- Panel: pestaña **Chats** en Envíos. API: `GET /api/chat/status`, `PUT /api/chat/settings`,
  `GET /api/chat/contacts` (+ `/{id}/messages`, `/{id}/send`, `/{id}/optout`), `POST /api/chat/telegram/connect`.

Prueba local sin enviar nada de verdad: [Mailpit](https://mailpit.axllent.org/) (`mailpit` y buzón
SMTP `localhost:1025`, seguridad «ninguna»; los correos se ven en http://localhost:8025).

### Tabla `agent_services`

`id`, `name`, `service_type` (`n8n`, `dify`, `make`, `zapier`, `coze`, `botpress`, `gemini`, `openai_compatible`), `endpoint_url`, `api_key`, `model_name`, `batch_size` (por defecto **10**), `is_active`, `daily_limit_reached`, `requests_count` y campos operativos (`priority`, `total_requests`, `consecutive_failures`, `last_error`, `last_used_at`, `limit_reached_at`, `quota_date`, `created_at`, `updated_at`).

Las respuestas de la API nunca devuelven la `api_key` completa (solo `api_key_masked`).

---

## Rotación de 10 en 10 (`ScraperOrchestrator`)

1. Se elige el **servicio en turno**: activo, sin `daily_limit_reached`, ordenado por `priority` e `id`.
2. Se toma un lote de `min(batch_size del trabajo, batch_size del servicio)` URLs (por defecto **10**) y se ejecutan como **10 tareas concurrentes** con `asyncio`.
3. Cada tarea: descarga el HTML público con `httpx` → limpia `<script>`/`<style>` con `BeautifulSoup4` → pre-extrae correos y teléfonos con `regex` → envía al servicio el texto recortado (cabecera, pie y fragmentos alrededor de candidatos) pidiendo JSON estricto `{"contacts": [{"email": "...", "phone": "..."}]}`.
4. Los datos devueltos por la IA se **verifican contra el contenido de la página** (se descartan alucinaciones) y se guardan con `service_origin = "internal_scraper"` y `extracted_by = <tipo de servicio>`.
5. Si el servicio responde **429**, **401/403**, **402** o errores de cuota, o acumula `MAX_SERVICE_FAILURES` fallos seguidos, se marca `daily_limit_reached = True` y las URLs no terminadas del lote **vuelven al frente de la cola** para el **siguiente servicio disponible**. Ninguna URL se pierde.
6. Modos de turno: `round_robin` (cada lote pasa al siguiente servicio) o `sticky` (el mismo servicio hasta agotarse).
7. Si no quedan servicios: continúa con el extractor regex interno (`fallback_to_regex=true`) o se detiene conservando la cola (`status = "exhausted"`).
8. Las cuotas se reinician manualmente (`/reset-limit`) o automáticamente al cambiar el día (`AUTO_RESET_DAILY_LIMITS`, zona `QUOTA_RESET_TIMEZONE`).
9. Optimización: las páginas sin ningún candidato no consumen cuota de IA (`SKIP_AI_WITHOUT_CANDIDATES`).

### Configuración por tipo de servicio

| Tipo | `endpoint_url` | `api_key` | `model_name` | Respuesta esperada |
|---|---|---|---|---|
| `gemini` | Opcional (por defecto `https://generativelanguage.googleapis.com/v1beta`) | API key de Google AI Studio | Modelo (por defecto `gemini-flash-lite-latest`) | `generateContent` con `responseMimeType: application/json` |
| `openai_compatible` | Base `/v1` (OpenAI, OpenRouter, Groq, Ollama, LM Studio…) | Bearer | Obligatorio | `/chat/completions` con `response_format: json_object` |
| `dify` | `https://api.dify.ai/v1` (chat), `…/workflows/run` o `…/completion-messages` | API key de la app | – | Texto/outputs con `{"contacts": [...]}` |
| `coze` | `https://api.coze.com/v1/workflow/run` (o `…/v3/chat`) | Token PAT | `workflow_id` (o `bot_id`) | `data` con `{"contacts": [...]}` |
| `n8n`, `make`, `zapier`, `botpress` | URL del webhook del flujo | Opcional (se envía como `Authorization: Bearer` y `X-API-Key`) | Opcional | Síncrona `{"contacts": [...]}` **o** 2xx sin contactos = tarea **delegada** (el flujo devuelve los contactos a `/api/webhook/ingest`) |

Cuerpo que reciben los webhooks (n8n/Make/Zapier/Botpress):

```json
{
  "task_id": "a1b2c3", "test": false, "job_id": "3adc0a9d02f9", "batch_id": "3adc0a9d02f9-b0001",
  "url": "https://empresa.com/contacto", "title": "Contacto", "content": "texto limpio…",
  "candidates": {"emails": ["ventas@empresa.com"], "phones": ["+573001234567"]},
  "instructions": "…", "response_format": {"contacts": [{"email": "…", "phone": "…"}]},
  "callback": {"url": "https://…/api/webhook/ingest", "header": "X-API-Key", "service_origin": "n8n", "batch_id": "…", "source_url": "…"}
}
```

---

## Endpoints

| Método | Ruta | Descripción |
|---|---|---|
| GET | `/api/health` | Estado del servidor y de la base de datos |
| GET | `/api/meta` | Catálogos (orígenes, tipos, valores por defecto), hora del servidor y configuración CORS |
| GET | `/api/stats` | Total de contactos, correos únicos, teléfonos únicos, servicios y desglose por `service_origin` (incluye `gemini`) y por extractor |
| GET | `/api/contacts` | Paginación (`page`, `page_size`), búsqueda `q` (correo/teléfono/URL), filtros `service_origin`, `batch_id`, `has`, orden `sort`/`order` |
| GET | `/api/contacts/export?format=csv\|json` | Descarga directa con los mismos filtros |
| DELETE | `/api/contacts/{id}` | Elimina un contacto |
| POST | `/api/scrape/start` | `{"urls": [...] \| "texto", "batch_size": 10, "use_ai": true, "fallback_to_regex": true, "respect_robots_txt": null, "rotation_mode": "round_robin", "service_ids": null}` |
| GET | `/api/scrape/status` | Pendientes, procesadas, servicio activo, lote en curso (con estado por URL), rotaciones, uso por servicio y eventos |
| POST | `/api/scrape/stop` | Detiene al terminar el lote en curso |
| GET | `/api/scrape/pending` | URLs que quedaron en la cola (para reanudar) |
| POST | `/api/webhook/ingest` | Recepción autenticada con `X-API-Key` |
| GET | `/api/webhook/info` | URL, cabecera, clave y ejemplos para el panel |
| POST | `/api/webhook/rotate-key` | Regenera la clave (si no viene de `WEBHOOK_API_KEY`) |
| GET | `/api/webhook/schema` | JSON Schema del payload (público) |
| GET | `/api/webhook/openapi.json` | OpenAPI del webhook para importarlo como herramienta/acción (Dify, Coze, Vertex AI, GPTs…) |
| GET | `/api/services` | Lista en orden de turno. La puede leer **cualquier usuario aprobado** (también viewer); el resto de rutas de servicios exige admin u operator |
| POST | `/api/services` | Crear |
| GET/PUT | `/api/services/{id}` | Ver (cualquier usuario aprobado) / editar (parcial; `api_key` vacía = borrar, omitida = conservar) |
| PATCH | `/api/services/{id}/toggle` | Activar/desactivar (`{"is_active": bool}` opcional) |
| POST | `/api/services/{id}/reset-limit` | Reiniciar cuota diaria |
| POST | `/api/services/reset-all` | Reiniciar cuota de todos |
| POST | `/api/services/{id}/test` | Prueba de conexión con una página de ejemplo |
| POST | `/api/services/test-config` | Prueba una URL/clave **sin guardarla** (mismo cuerpo que crear; `service_id` opcional para reutilizar la clave guardada) |
| DELETE | `/api/services/{id}` | Eliminar |
| GET | `/api/services/export` | Exporta la configuración de todos los agentes (`?include_keys=false` para omitir las claves). Admin u operator |
| POST | `/api/services/import` | Importa un archivo exportado: `mode=merge` (crea/actualiza sin duplicar) o `replace` (además elimina los que no están); `dry_run=true` = vista previa. Todo o nada |
| GET | `/api/logs` | Logs del backend: `since_id`, `limit`, `level=INFO,WARN,ERROR`, `category=rotation,webhook,crm,audit…` |
| GET | `/api/logs/stream` | Logs en tiempo real por Server-Sent Events (`since_id`, `backlog`, `Last-Event-ID`) |
| DELETE | `/api/logs` | Limpia el buffer de logs del backend |
| * | `/items` | Endpoints originales del proyecto |
| * | `/api/crm/*` | Módulo CRM: `auth`, `admin/users`, `suppressions` (decline, import, check), `eligibility`, `compliance`, `audit`, `summary` (ver [`docs/CRM.md`](docs/CRM.md)) |
| * | `/api/suppressions/*`, `/api/admin/users/*` | Alias con las rutas originales del microservicio CRM |

### CORS y conexión desde el frontend

El panel permite cambiar en caliente la URL base del backend (pestaña **Conexión**). Para que funcione desde cualquier puerto o equipo de la red local sin tocar la configuración:

- `CORS_ORIGINS`: orígenes fijos (por defecto `localhost`/`127.0.0.1` en los puertos 5173 y 4173).
- `CORS_ORIGIN_REGEX`: además acepta, en cualquier puerto, `localhost`, `127.0.0.1`, `[::1]`, redes privadas `10.x`, `172.16-31.x`, `192.168.x` y nombres `*.local`. Vacío lo desactiva.
- `CORS_ALLOW_ALL=true`: acepta cualquier origen (frontend publicado en otro dominio o túnel).
- Se expone `Content-Disposition` (nombre del archivo exportado) y se responde a la verificación *Private Network Access* de Chrome.

Si defines `ADMIN_API_KEY`, todas las rutas `/api/*` excepto `health`, `meta`, `webhook/ingest`, `webhook/schema` y `webhook/openapi.json` exigen `X-Admin-Key` (o `Authorization: Bearer`).

---

## Terminal en tiempo real (logs)

Todo lo que ocurre en el servidor se guarda en un buffer circular en memoria (`LOG_BUFFER_SIZE`, 2000 entradas por defecto) y se reparte en vivo a la pestaña **Terminal** del frontend:

| Categoría | Qué registra |
|---|---|
| `server` | Arranque/parada de FastAPI y uvicorn, errores no controlados |
| `http` | Peticiones a `/api` con estado y duración (se omiten las consultas periódicas del panel salvo que fallen) |
| `orchestrator` | Inicio/fin de trabajos y resultado de cada URL (✓ nuevos/duplicados, ✗ errores de descarga) |
| `rotation` | Asignación de cada lote de 10 al servicio en turno, cambios de turno y servicios agotados (429, 401/403, fallos repetidos) |
| `fallback` | Reintentos, paso al extractor regex y tareas delegadas a webhooks asíncronos |
| `webhook` | Cada ingesta en `/api/webhook/ingest` (recibidos, válidos, nuevos, duplicados) y claves rechazadas |
| `services` | Alta, edición, activación, pruebas y reinicio de cuotas |
| `contacts` | Exportaciones y eliminaciones |
| `crm` | Módulo CRM: contactos bloqueados por la lista de exclusión (webhook y scraper), URLs omitidas, bajas y re-sincronizaciones |
| `audit` | Cada evento guardado en la bitácora `audit_events` (aprobaciones, roles, bajas, importaciones, bloqueos) |

Formato de cada entrada:

```json
{"id": 42, "ts": "2026-12-04T15:18:38.737Z", "source": "backend", "level": "WARN", "category": "rotation", "message": "…", "logger": "publicity_ton.rotation"}
```

- Polling: `GET /api/logs?since_id=41` devuelve solo lo nuevo.
- Streaming: `GET /api/logs/stream` (SSE, evento `log` y evento `clear`). Con `ADMIN_API_KEY` activa, el stream acepta `?admin_key=` porque `EventSource` no envía cabeceras.
- Los mismos mensajes salen por consola con el formato `NIVEL [categoría] mensaje`. Al detener el servidor (Ctrl+C o `--reload`) los streams abiertos se cierran para no bloquear el apagado.

---

## Webhook para agentes externos

```bash
curl -X POST http://127.0.0.1:8000/api/webhook/ingest \
  -H "Content-Type: application/json" \
  -H "X-API-Key: TU_CLAVE" \
  -d '{
    "service_origin": "gemini",
    "batch_id": "lote-001",
    "source_url": "https://empresa.com/contacto",
    "contacts": [
      {"email": "ventas@empresa.com", "phone": "+57 300 123 4567"},
      {"email": "soporte@empresa.com"}
    ]
  }'
```

Respuesta:

```json
{"status": "ok", "service_origin": "gemini", "batch_id": "lote-001", "received": 2, "valid": 2, "invalid": 0, "saved": 2, "ignored_duplicates": 0, "suppressed": 0, "suppressed_by_reason": {}, "dry_run": false}
```

`suppressed` cuenta los contactos que **no se guardaron** porque están en la lista de exclusión.
`suppressed_by_reason` los separa en `email`, `phone` y `company_domain` (empresa dada de baja por NIT).
Si la lista no responde, la ingesta devuelve `503` y no guarda nada.
Para consultar antes de enviar: `POST /api/crm/compliance/check-contacts` (mismo formato, no guarda).

Formatos aceptados (pensados para flujos no-code y salidas de LLM):

- `{"contacts": [...]}` · lista directa `[...]` · `{"contacts": "<json en texto>"}` · `{"emails": [...], "phones": [...]}` · un único `{"email": "...", "phone": "..."}`.
- Alias de campos: `correo`, `mail`, `telefono`, `tel`, `phone_number`, `celular`, `url`, `website`…
- `service_origin` también por query `?service_origin=n8n` o cabecera `X-Service-Origin`. Valores desconocidos → `custom_agent`.
- `"dry_run": true` valida y cuenta duplicados sin guardar.

---

## Usuarios registrados, contactos empresariales y lista de exclusión (PostgreSQL)

Guía completa: [`docs/POSTGRES_RAILWAY.md`](docs/POSTGRES_RAILWAY.md).

- **Bloque 1 (`public`)**: `app_users` (nadie entra sin `is_approved` + `is_active`; roles admin,
  operator y viewer) y `company_contacts` (razón social, NIT único con DV, correo, teléfonos, etc.).
- **Bloque 2 (`optout`)**: `optout.excluded_contacts`, la lista global de quienes declinaron recibir
  publicidad. Tiene su propia conexión (`OPTOUT_DATABASE_URL`, vacía = misma base) y triggers que
  marcan como `unsubscribed` cualquier contacto que coincida.
- En Railway: `DATABASE_URL=${{Postgres.DATABASE_URL}}`, `AUTH_JWT_SECRET`, `ADMIN_API_KEY` y Pre-Deploy
  Command `python -m app.cli db-init`. En local sigue funcionando con SQLite.
- Primer admin: desde el panel (pantalla de inicio → «Crear la cuenta de administrador», pide la
  `ADMIN_API_KEY`) o con `python -m app.cli create-admin --email tu@correo.co --name "Tu nombre"`.
- Permisos del panel: **viewer** solo ve la lista de servicios (agentes IA); **operator** usa todo el
  panel; **admin** además aprueba solicitudes y gestiona usuarios.
- Módulo CRM: los mismos datos se gestionan también con el contrato del antiguo CRM en `/api/crm/*`
  (ver [`docs/CRM.md`](docs/CRM.md)). `python -m app.cli crm-import --from-url …` trae los datos de
  una base del CRM anterior.

## Despliegue en Railway

Proyecto `insightful-truth`, servicio **Publicity-Ton-Back** (configuración aplicada; detalle en
[`docs/POSTGRES_RAILWAY.md`](docs/POSTGRES_RAILWAY.md) §3):

| Ajuste | Valor |
|---|---|
| Start Command | `python -m uvicorn app.main:app --host 0.0.0.0 --port $PORT --proxy-headers --forwarded-allow-ips="*" --workers 1` (igual que el `Procfile`) |
| Pre-Deploy Command | `python -m app.cli db-init` |
| Healthcheck | `/api/health` (120 s) |
| Dominio | `https://publicity-ton-back-production.up.railway.app` |
| Base de datos | `DATABASE_URL=${{Postgres.DATABASE_URL}}` (red privada) |

Un solo worker: el orquestador guarda el trabajo en memoria.

---

## Uso responsable

El sistema guarda datos de contacto publicados abiertamente. Las rutas de envío están apagadas por defecto y solo envían con un enlace de baja que funcione, dirección física y lista de exclusión. Por defecto respeta `robots.txt`, se identifica con un User-Agent propio, bloquea redes privadas y solo guarda correos y teléfonos. Verifica que el uso que hagas de los datos cumpla la normativa de protección de datos aplicable en tu país y los términos de los sitios consultados.
