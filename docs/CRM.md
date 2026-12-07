# Módulo CRM integrado

El CRM (antes el microservicio **Publicity-Ton-CRM**: Node.js + Express + Prisma) ahora vive
**dentro del backend** como el paquete `app/crm/`. Comparte la base de datos, los usuarios, las
sesiones y la terminal de logs con el resto de la API. Ya no hay un segundo servicio que desplegar.

| Antes (Node/Prisma) | Ahora (FastAPI/SQLAlchemy) |
|---|---|
| `src/routes/auth.ts` | `app/crm/routers/auth.py` → `/api/crm/auth/*` (usa la lógica de `/api/auth`) |
| `src/routes/adminUsers.ts` | `app/crm/routers/admin_users.py` → `/api/crm/admin/users/*` (+ alias `/api/admin/users/*`) |
| `src/routes/suppressions.ts` | `app/crm/routers/suppressions.py` → `/api/crm/suppressions/*` (+ alias `/api/suppressions/*`) |
| `src/services/marketing.ts` | `app/crm/marketing.py` (`get_marketing_eligibility`, `can_send_marketing_email`, `filter_sendable_emails`) |
| `src/services/suppressions.ts` | `app/core/optout.py` → `register_exclusion` / `import_exclusions` (con los campos del CRM) |
| `src/lib/tokens.ts` (enlace de baja, firma HMAC) | `app/core/tokens.py` + `app/crm/signatures.py` |
| `src/lib/normalize.ts` | `app/core/normalizer.py` + `app/core/nit.py` (ya existían) |
| `src/middleware/auth.ts` | `app/security.py` (ya existía: relee al usuario en cada petición) |
| Trigger `app_users_guard` | Trigger `app_users_20_guard` en `sql/postgres_schema.sql` |
| `sql/001_schema.sql` | `sql/postgres_schema.sql` (una sola fuente de verdad) |
| — | **Nuevo**: filtro de la ingesta y el scraper, bitácora `audit_events`, logs `crm`/`audit` |

---

## 1. Datos (una sola base)

| CRM | Backend unificado | Notas |
|---|---|---|
| `app_users` | `app_users` | Roles `ADMIN/OPERATOR/VIEWER` → `admin/operator/viewer` (las rutas del CRM responden en mayúsculas) |
| `company_contacts` | `company_contacts` + **`lead_source`**, **`tags`** | `contact_person_name` → `contact_name`, `contact_person_role` → `role_title`, `industry_sector` → `industry`, `website_url` → `website`. El NIT se guarda como base + DV (`900123456` + `8`) |
| `unsubscribed_contacts` | `optout.excluded_contacts` + **`decline_reason`**, **`ip_address`**, **`user_agent`**, **`contact_id`**, **`phone`** | `decline_source` ↔ `source`: `MANUAL_ADMIN`↔`manual`, `EXTERNAL_IMPORT`↔`import`, `FUTURE_EMAIL_LINK`↔`future_email_unsubscribe`, `API_WEBHOOK`↔`webhook` |
| — | `contacts` + **`suppressed_at`**, **`suppressed_reason`** | Datos recolectados que coinciden con la lista de exclusión |
| — | **`audit_events`** | Bitácora de solo inserción |

Las reglas del CRM que vivían en la base siguen ahí (PostgreSQL):

- `is_approved` solo pasa a `true` con `approved_by` = un admin aprobado y activo. El primer admin
  y la CLI (modo mantenimiento) son las únicas excepciones.
- Los datos de una aprobación (`approved_by`, `approved_at`) no se reescriben.
- No se puede eliminar, desactivar, desaprobar ni degradar al último admin activo.
- Nadie se aprueba a sí mismo.
- Una baja marca como `unsubscribed` al contacto con ese correo y a toda la empresa si trae NIT.
  Un contacto excluido no puede volver a `active`.
- `public.can_send_marketing_email(email)` y la vista `v_marketing_sendable_contacts`.
- `audit_events` rechaza `UPDATE` y `DELETE`.

---

## 2. Cumplimiento en la ingesta y en el scraper

Antes de guardar, `save_contacts` (lo usan **`POST /api/webhook/ingest`** y el **motor de
scraping**) pasa cada contacto por `app/crm/guard.py`. Un contacto **no se guarda** si:

| Motivo (`suppressed_by_reason`) | Regla |
|---|---|
| `email` | Su correo está en la lista de exclusión |
| `phone` | Su teléfono coincide con el de una baja (se comparan los últimos 10 dígitos: `+57 300 123 4567` = `3001234567`) |
| `company_domain` | Su correo pertenece al dominio de una empresa que se dio de baja **por NIT** (también subdominios). El dominio sale del correo de la baja y del correo y la web de `company_contacts` con ese NIT. Nunca se bloquean dominios gratuitos (gmail.com, hotmail.com…) ni redes sociales |

- **Webhook**: la respuesta añade `suppressed` y `suppressed_by_reason`. `valid = saved + ignored_duplicates + suppressed`.
  Con `dry_run: true` se cuentan sin guardar.
- **Falla cerrada**: si la lista no responde, el webhook devuelve **503** con `Retry-After: 30`
  y no guarda nada. n8n, Make o Zapier pueden reintentar.
- **Scraper**: las URL de una empresa dada de baja por NIT **no se descargan**. Quedan con el
  estado `suppressed`, y también se revisa la URL final tras una redirección. Los contactos
  excluidos de las demás páginas no se guardan. El estado del trabajo añade `suppressed`,
  `suppressed_urls` y `suppressed_by_reason`.
- **Bajas nuevas sobre datos ya guardados**: al registrar una baja se marcan los contactos
  recolectados que coinciden (`contacts.suppressed_at`). `GET /api/contacts` muestra
  `suppressed`, y `GET /api/contacts/export` los **omite** salvo que se pida `include_suppressed=true`.
  `POST /api/crm/compliance/purge-suppressed?dry_run=false` los borra definitivamente.
- Cada bloqueo queda en la terminal (categoría `crm`) y en la auditoría (`ingest.blocked`, `scrape.blocked`).
- `OPTOUT_ENFORCE_ON_INGEST=false` desactiva el filtro y `OPTOUT_BLOCK_COMPANY_DOMAINS=false` desactiva
  la regla de dominio. No se recomienda desactivar ninguno de los dos.

**Consulta previa para agentes** (no guarda nada, mismo formato flexible que el webhook):

```bash
curl -X POST https://TU-BACKEND/api/crm/compliance/check-contacts \
  -H "X-API-Key: $WEBHOOK_API_KEY" -H "Content-Type: application/json" \
  -d '[{"correo":"gerencia@empresa.co"},{"telefono":"+57 300 123 4567"}]'
# → {"received":2,"allowed":1,"blocked":1,"results":[{"reason":"SUPPRESSED_EMAIL",...},{"reason":"OK",...}]}
```

---

## 3. Rutas

Errores en las rutas del CRM: `{"error": {"code", "message", "details"}, "detail": …}`. Se envían
los dos formatos, así que sirven tanto para los clientes del CRM como para el panel. Las demás rutas
del backend no cambian.

### `/api/crm/auth` (misma lógica, límites y usuarios que `/api/auth`)
| Método | Ruta | Respuesta |
|---|---|---|
| POST | `/login` `{email, password}` | `{accessToken, tokenType:"Bearer", expiresIn (s), user}` |
| GET | `/me` | `{user}` |
| POST | `/change-password` `{currentPassword, newPassword}` | `{status:"ok", message, accessToken}`. Las demás sesiones se cierran y llega un token nuevo |
| POST | `/request-access` `{fullName, email, password}` | `202 {status:"pending"}` (si `ALLOW_SELF_REGISTRATION=true`) |

### `/api/crm/admin/users` (solo ADMIN; alias `/api/admin/users`)
| Método | Ruta | Descripción |
|---|---|---|
| GET | `?status=pending\|approved\|revoked\|all` | `{users:[…]}` con `approvedBy {id, fullName, email}` |
| POST | `` `{fullName, email, role?=OPERATOR, password?, approve?=true}` | `201 {user, temporaryPassword?}` |
| POST | `/{id}/approve` `{role?}` | Otorga el acceso (auditado) |
| POST | `/{id}/revoke` · `/{id}/restore` | Revoca o devuelve el acceso (`SELF_REVOKE`, `LAST_ADMIN`) |
| PATCH | `/{id}/role` `{role}` | `SELF_DEMOTE` si te quitas ADMIN a ti mismo |
| POST | `/{id}/reset-password` | `{user, temporaryPassword}` |

### `/api/crm/suppressions` (alias `/api/suppressions`) — misma tabla que `/api/optout`
| Método | Ruta | Quién | Descripción |
|---|---|---|---|
| POST | `/decline` | ver §4 | Registrar una baja (`201 created` · `200 already_suppressed`) |
| GET | `/decline?token=` | público* | Página de confirmación con motivo opcional |
| POST | `/import` `{records:[{email, nit?, phone?, decline_reason?, campaign_reference?, declined_at?}]}` | ADMIN | Hasta 5000 → `201 {received, inserted, already_suppressed, invalid:[{index, error}]}` |
| GET | `?q=&source=&page=&page_size=` | usuario aprobado | `{items, total, page, page_size, pages}` |
| GET | `/check?email=` | usuario o `X-API-Key` | `getMarketingEligibility` |
| GET | `/unsubscribe-url?email=&campaign=` | ADMIN | Enlace firmado y cabeceras `List-Unsubscribe` |

\* Requiere `OPTOUT_PUBLIC_UNSUBSCRIBE_ENABLED=true`.

### Elegibilidad, cumplimiento, auditoría
| Método | Ruta | Quién | Descripción |
|---|---|---|---|
| GET | `/api/crm` | público | Información del módulo (sin datos) |
| GET | `/api/crm/summary` | usuario aprobado | Bajas por origen/motivo, contactos por estado/origen, elegibles, usuarios y recolectados excluidos |
| GET | `/api/crm/eligibility?email=` | usuario o `X-API-Key` | `{allowed, reason, email, contactId?, marketingStatus?, suppressedAt?, matchedDomain?}` |
| POST | `/api/crm/eligibility/filter` `{emails:[…]}` | usuario o `X-API-Key` | `{sendable, blocked:[{email, reason}], invalid}` |
| POST | `/api/crm/compliance/check-contacts` | usuario o `X-API-Key` | Consulta previa (§2) |
| POST | `/api/crm/compliance/resync` | ADMIN | Re-aplica la lista a contactos empresariales y recolectados |
| POST | `/api/crm/compliance/purge-suppressed?dry_run=` | ADMIN | Cuenta o borra los recolectados excluidos |
| GET | `/api/crm/audit?action=user.*&actor=&actor_type=&entity_type=&entity_id=&since=&until=` | ADMIN | Bitácora paginada |
| GET | `/api/crm/audit/export` | ADMIN | Bitácora en CSV |

Motivos de elegibilidad: `OK` · `INVALID_EMAIL` · `EMAIL_SUPPRESSED` · `NIT_SUPPRESSED` ·
`COMPANY_DOMAIN_SUPPRESSED` · `CONTACT_NOT_FOUND` · `CONTACT_NOT_ACTIVE`.

---

## 4. Registrar bajas: los tres modos de `POST /decline`

**Manual** (ADMIN u OPERATOR):
```bash
curl -X POST https://TU-BACKEND/api/crm/suppressions/decline \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"email":"gerencia@empresa.co","nit":"900123456-8","decline_reason":"NO_INTERESA","campaign_reference":"CAMP-2026-12"}'
```
`decline_source`: `MANUAL_ADMIN` (por defecto) o `EXTERNAL_IMPORT`. Con `nit` la baja aplica a toda la
empresa, y un NIT con DV incorrecto responde `422 INVALID_NIT`. `phone` es opcional y también bloquea
ese teléfono en la ingesta.

**Webhook firmado** (requiere `SUPPRESSION_WEBHOOK_SECRET`). Se firma el cuerpo **exacto**:
```
X-Signature: t=<unix>,v1=<hex(HMAC_SHA256(secreto, "<t>.<cuerpo>"))>
```
Nodo *Code* de n8n (JavaScript) antes de un *HTTP Request* con «Body: raw JSON = {{$json.body}}»:
```js
const crypto = require('crypto');
const body = JSON.stringify({ email: $json.email, decline_reason: 'SPAM' });
const t = Math.floor(Date.now() / 1000);
const v1 = crypto.createHmac('sha256', $env.SUPPRESSION_WEBHOOK_SECRET).update(`${t}.${body}`).digest('hex');
return [{ json: { body, signature: `t=${t},v1=${v1}` } }];
```
Las firmas tienen 300 s de validez (`SUPPRESSION_WEBHOOK_TOLERANCE_SECONDS`), lo que evita reenvíos.
Para probar: `python -m app.cli sign-webhook '{"email":"x@cliente.co"}'`.
Sin firma también puedes usar `POST /api/optout/webhook` con la `X-API-Key` (ya existía).

**Enlace público** (futuros correos; `OPTOUT_PUBLIC_UNSUBSCRIBE_ENABLED=true`):
`GET /api/crm/suppressions/unsubscribe-url?email=…&campaign=…` devuelve la URL y las cabeceras
`List-Unsubscribe` / `List-Unsubscribe-Post: List-Unsubscribe=One-Click` (RFC 8058).
Los enlaces caducan a los `UNSUBSCRIBE_TOKEN_TTL_DAYS` (365) días. Los de `/api/optout/unsubscribe-link`
usan la misma firma y funcionan en ambas rutas. Se guardan la IP y el User-Agent como prueba.

Todas las bajas son **idempotentes**: si el correo ya estaba, se conservan la fecha, el origen y el
motivo originales (valor probatorio, Ley 1581 de 2012).

---

## 5. Antes de cualquier envío futuro

```python
from app.crm.marketing import can_send_marketing_email, filter_sendable_emails
from app.database import SessionLocal, optout_session

if not can_send_marketing_email(destinatario):
    return
with SessionLocal() as db, optout_session() as odb:
    lote = filter_sendable_emails(destinatarios, db, odb)   # lote.sendable / lote.blocked / lote.invalid
```
En SQL: `SELECT can_send_marketing_email('x@empresa.co')` o leer `v_marketing_sendable_contacts`.

---

## 6. Auditoría y logs en tiempo real

- Tabla `audit_events`: `occurred_at`, `actor_type` (`user`, `admin_key`, `webhook_key`,
  `signed_webhook`, `unsubscribe_link`, `system`, `cli`), `actor_id`, `actor_label`, `action`, `entity_type`,
  `entity_id`, `summary`, `details` (JSON), `ip_address`, `user_agent`, `request_id`.
- Acciones: `auth.login`, `auth.login_failed`, `auth.access_requested`, `auth.password_changed`,
  `auth.bootstrap_admin`, `user.create|approve|deactivate|activate|role_change|reset_password|reject|admin_enabled`,
  `company_contact.create|update|delete`, `suppression.create|import|delete|resync`, `ingest.blocked`,
  `scrape.blocked`, `contacts.purge_suppressed`, `crm.import`.
- Cada respuesta lleva `X-Request-ID`. Si lo envías, se respeta y queda en el evento, así puedes cruzar
  el log con la auditoría.
- Terminal (`GET /api/logs`, `GET /api/logs/stream`): dos categorías nuevas, **`crm`** (bloqueos de
  ingesta y scraper, bajas, re-sincronizaciones) y **`audit`** (una línea por evento guardado).
- Retención: `python -m app.cli audit-prune --days 1825` borra los eventos más antiguos.
  Usa el modo mantenimiento, porque la API nunca borra eventos.

---

## 7. Migrar datos desde la base del antiguo CRM

```bash
# desde tu equipo (o `railway ssh` en el servicio)
DATABASE_URL="<DATABASE_PUBLIC_URL del Postgres del backend>" \
python -m app.cli crm-import --from-url "postgresql://usuario:clave@host:5432/publicity_crm" --dry-run
# si los números cuadran, sin --dry-run
```
- Conserva los UUID, los hashes Argon2id (las contraseñas siguen funcionando) y las fechas.
  También conserva quién aprobó a quién.
- Se puede repetir: omite lo que ya existe (mismo correo, NIT o id).
- Al terminar re-aplica la lista a todos los contactos y deja el evento `crm.import`.
- En Railway, a la fecha de esta integración, las dos bases PostgreSQL del proyecto estaban vacías,
  así que no había nada que migrar.

---

## 8. Diferencias deliberadas con el microservicio

| Tema | CRM (Node) | Backend unificado |
|---|---|---|
| Política de contraseñas | 12 caracteres y 3 tipos | La del backend: `PASSWORD_MIN_LENGTH` (10) con letras y números, sin contener el correo |
| Sesión | JWT de 15 min (`JWT_EXPIRES_IN`) | `AUTH_TOKEN_TTL_MINUTES` (480); `expiresIn` en segundos |
| Cambio de contraseña | No cerraba otras sesiones | Las cierra y devuelve `accessToken` nuevo |
| Revocar | Solo `is_active` | Además incrementa `token_version` (corte inmediato) |
| Registro cerrado | `404` | `403 REGISTRATION_CLOSED` (como `/api/auth/register`) |
| `corporate_email` | Único | Indexado, no único (como ya era en el backend) |
| NIT en la lista | `900123456-8` | Base `900123456` (las rutas del CRM lo muestran con DV) |
| Variables | `JWT_SECRET`, `UNSUBSCRIBE_TOKEN_SECRET`, `PUBLIC_UNSUBSCRIBE_ENABLED`, `ALLOW_ACCESS_REQUESTS` | `AUTH_JWT_SECRET`, `OPTOUT_TOKEN_SECRET`*, `OPTOUT_PUBLIC_UNSUBSCRIBE_ENABLED`*, `ALLOW_SELF_REGISTRATION`* (*se aceptan también los nombres del CRM) |
