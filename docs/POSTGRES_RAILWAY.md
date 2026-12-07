# PostgreSQL en Railway: usuarios registrados y lista de exclusión

> **Módulo CRM integrado.** Las tablas del antiguo microservicio CRM viven aquí. `app_users` y
> `company_contacts` se comparten, y `company_contacts` suma `lead_source` y `tags`.
> `unsubscribed_contacts` corresponde a `optout.excluded_contacts`, que suma `decline_reason`,
> `phone`, `ip_address`, `user_agent` y `contact_id`. Además hay una tabla nueva, `audit_events`.
> Las reglas de aprobación del CRM también las aplica la base (trigger `app_users_20_guard`).
> Detalle: [`CRM.md`](CRM.md).

Esta guía describe las dos estructuras de datos nuevas de Publicity-Ton-Back, cómo quedan en
un único servicio PostgreSQL de Railway y cómo se usan desde la API.

| Bloque | Dónde vive | Tablas | Conexión |
|---|---|---|---|
| 1 · Usuarios y datos de la página | esquema `public` | `app_users`, `company_contacts` (+ `contacts`, `agent_services` del scraper) | `DATABASE_URL` |
| 2 · Lista de exclusión publicitaria | esquema `optout` | `optout.excluded_contacts` | `OPTOUT_DATABASE_URL` (vacía = misma base) |

---

## 1. Decisión: una base, dos esquemas

En Railway **un servicio PostgreSQL = un servidor**. Hay tres formas de separar los bloques:

| Opción | Coste | Trigger que marca excluidos | Complejidad |
|---|---|---|---|
| **A. Misma base, esquemas `public` + `optout` (recomendada)** | Ninguno extra | ✅ Sí, dentro de la base | Una sola variable |
| B. Dos bases en el mismo servidor (`CREATE DATABASE`) | Ninguno extra | ❌ PostgreSQL no permite triggers ni JOIN entre bases | Dos URLs y la propagación la hace la app |
| C. Dos servicios PostgreSQL | Se paga la RAM, CPU y volumen de dos servidores | ❌ | La más alta |

**Se elige la A.** El bloque 2 queda aislado: tiene su propio esquema, su propia base declarativa
(`OptoutBase`), su propio motor y pool de conexiones (`optout_engine`) y, si quieres, su propio rol
con permisos mínimos (ver §7). Así se cumplen los dos requisitos a la vez:

- la lista de exclusión está separada y puede moverse a otra base cambiando una sola variable;
- PostgreSQL garantiza con triggers que ningún contacto excluido quede como `active`, aunque se
  inserte por SQL, por n8n o por una importación.

El código también soporta la opción B. Si `OPTOUT_DATABASE_URL` apunta a otra base, el backend
aplica allí la parte `optout` del script. Además omite los triggers entre bloques y hace la misma
propagación desde Python (`app/core/optout.py`). Las pruebas pasan en los dos modos.

---

## 2. Modelo de datos

```
 ESQUEMA public (bloque 1)                                ESQUEMA optout (bloque 2)
┌────────────────────────────────────┐                   ┌───────────────────────────────────┐
│ app_users                          │                   │ excluded_contacts                 │
├────────────────────────────────────┤                   ├───────────────────────────────────┤
│ id             uuid PK             │◄──┐               │ id            uuid PK             │
│ full_name      varchar(150)        │   │ approved_by   │ email         varchar(254) UNIQUE │
│ email          varchar(254) UNIQUE │   │ (auto-FK)     │ nit           varchar(20)  idx    │
│ password_hash  varchar(255)        │───┘               │ reason        varchar(500)        │
│ role           admin|operator|viewer                   │ source        manual|import|      │
│ is_approved    bool  (false)       │                   │               future_email_unsub..│
│ is_active      bool  (true)        │                   │               |webhook            │
│ approved_by    uuid FK→app_users   │                   │ campaign_ref  varchar(120)        │
│ approved_at    timestamptz         │                   │ declined_at   timestamptz         │
│ token_version  int                 │                   │ notes         text                │
│ last_login_at  timestamptz         │                   │ registered_by uuid (sin FK)       │
│ created_at / updated_at            │                   │ created_at / updated_at           │
└───────────────┬────────────────────┘                   └──────────────┬────────────────────┘
                │ 1                                                     │
                │ created_by / updated_by (ON DELETE SET NULL)          │ email = corporate_email
                │ N                                                     │   o nit = nit
┌───────────────▼────────────────────┐   triggers (misma base)          │
│ company_contacts                   │◄─────────────────────────────────┘
├────────────────────────────────────┤   • alta de exclusión → contactos 'unsubscribed'
│ id               uuid PK           │   • alta/edición de contacto excluido → 'unsubscribed'
│ company_name     varchar(200)      │   • reactivar un excluido → error 23514
│ nit              varchar(20) UNIQUE│
│ nit_dv           smallint (DIAN)   │   vista public.v_marketing_sendable_contacts
│ corporate_email  varchar(254) idx  │   = activos, con correo y fuera de la lista
│ phone_number / secondary_phone     │
│ contact_name / role_title          │
│ industry / city / country (ISO-2)  │
│ website / notes                    │
│ marketing_status active|unsubscribed|bounced
│ created_by / updated_by  uuid FK   │
│ created_at / updated_at            │
└────────────────────────────────────┘
```

Decisiones de diseño:

- **UUID** como clave primaria: `gen_random_uuid()` viene incluido desde PostgreSQL 13, así que no
  hace falta ninguna extensión.
- **`VARCHAR` + `CHECK`** para roles, estados y orígenes en vez de `ENUM` nativos, porque
  añadir o retirar un valor es más sencillo.
- **NIT**:
  - Se guarda la **base sin DV** como clave única (`900123456`) y el DV aparte (`nit_dv`), calculado
    con el algoritmo módulo 11 de la DIAN.
  - Se acepta `900.123.456-7`, `900123456-7` o `900123456`. Un DV incorrecto se rechaza.
  - Para empresas de otro país (`country` ≠ `CO`) la identificación se guarda tal cual.
- **Exclusión por NIT**: si una baja incluye NIT, se excluye a toda la empresa. Si solo
  quieres excluir a la persona, deja el NIT vacío.
- **`token_version`**: se incrementa al cambiar o restablecer la contraseña y al cambiar el rol, y
  así invalida los tokens ya emitidos. Desactivar una cuenta corta el acceso al instante, porque cada
  petición vuelve a leer al usuario.
- **Normalización en la base**: los triggers ponen el correo en minúsculas y separan el NIT y el DV,
  así que los datos quedan limpios aunque se carguen fuera de la API.

El script completo está en [`sql/postgres_schema.sql`](../sql/postgres_schema.sql). Es idempotente
y está dividido en secciones (`common`, `app`, `optout`, `link`).

---

## 3. Configuración en Railway (aplicada al proyecto `insightful-truth`)

Proyecto `549960b6-e177-4ab0-949c-588b8432cb84`, entorno **production**. Servicios:

| Servicio | Uso |
|---|---|
| **Publicity-Ton-Back** | Este backend (con el módulo CRM integrado). Repo `CarlosGabrielMunozReyes64-313/Publicity-Ton-Back`, rama `main`, Railpack |
| **Postgres** | Base única: esquemas `public` + `optout` (bloques 1 y 2, CRM y auditoría) |
| **Postgres-a0X1** | **Sin uso.** El CRM ya no es un servicio aparte. Puedes eliminarlo o usarlo como `OPTOUT_DATABASE_URL` (modo base separada, sin triggers entre bloques) |

**Por qué fallaba el despliegue**: Railpack detectaba Python pero no un comando de arranque, porque la
app está en `app/main.py` y no en la raíz. Ahora está definido en el servicio y en el `Procfile`.

### Settings → Deploy (ya configurado)
| Ajuste | Valor |
|---|---|
| Custom Start Command | `python -m uvicorn app.main:app --host 0.0.0.0 --port $PORT --proxy-headers --forwarded-allow-ips="*" --workers 1` |
| Pre-Deploy Command | `python -m app.cli db-init` (aplica el esquema y re-aplica la lista de exclusión a los contactos recolectados; si falla, el despliegue no sale) |
| Healthcheck Path / Timeout | `/api/health` / 120 s |
| Restart Policy | `ON_FAILURE`, 5 reintentos |
| Dominio público | `https://publicity-ton-back-production.up.railway.app` (puerto que asigna Railway en `$PORT`) |
| Réplicas | 1 (el orquestador del scraper guarda el trabajo en memoria: no escales a más de una) |

`railway.json` y `railway.toml` están en desuso en Railway: no se crean. El `Procfile` del repo
lleva el mismo comando, por si algún día se borra el Start Command del panel.

### Variables del servicio Publicity-Ton-Back (ya configuradas)

| Variable | Valor |
|---|---|
| `DATABASE_URL` | `${{Postgres.DATABASE_URL}}` (referencia; red privada, sin coste de salida) |
| `AUTH_JWT_SECRET` | aleatoria de 64 caracteres (generada) |
| `ADMIN_API_KEY` | `adm_…` aleatoria (generada): protege el panel de scraping y `bootstrap-admin` |
| `WEBHOOK_API_KEY` | `pt_…` aleatoria (generada): n8n, Dify, Make, Zapier, Coze, Botpress, Gemini |
| `OPTOUT_TOKEN_SECRET` | aleatoria de 64 caracteres (generada): firma de los enlaces de baja |
| `SUPPRESSION_WEBHOOK_SECRET` | aleatoria de 64 caracteres (generada): webhook de bajas firmado (`X-Signature`) |
| `PUBLIC_BASE_URL` | `https://${{RAILWAY_PUBLIC_DOMAIN}}` |
| `CORS_ORIGINS` | `https://publicity-ton-front.vercel.app,http://localhost:5173,http://127.0.0.1:5173` |
| `CORS_ORIGIN_REGEX` | orígenes locales/LAN (por defecto) + `https://publicity-ton-front(-…)?.vercel.app` (despliegues *preview* de Vercel) |
| `DB_AUTO_MIGRATE` | `true` |
| `OPTOUT_ENFORCE_ON_INGEST` | `true` |
| `OPTOUT_BLOCK_COMPANY_DOMAINS` | `true` |
| `OPTOUT_PUBLIC_UNSUBSCRIBE_ENABLED` | `false` (actívala cuando existan las campañas) |
| `ALLOW_SELF_REGISTRATION` | `true` |
| `LOG_LEVEL` | `INFO` |
| `RAILPACK_PYTHON_VERSION` | `3.13` |
| `PYTHONUNBUFFERED` | `1` |

Los valores de las claves se leen en *Publicity-Ton-Back → Variables* (o `railway variables`).
`OPTOUT_DATABASE_URL` no se define: vacía significa misma base con esquema `optout` y triggers.
El panel (`publicity-ton-front` en Vercel) solo necesita `VITE_API_URL=https://publicity-ton-back-production.up.railway.app`.
Si le pones un dominio propio, añádelo a `CORS_ORIGINS`.

### Primer administrador
Mientras no exista ningún admin:
```bash
curl -X POST https://publicity-ton-back-production.up.railway.app/api/auth/bootstrap-admin \
  -H "X-Admin-Key: $ADMIN_API_KEY" -H "Content-Type: application/json" \
  -d '{"full_name":"Gabriel","email":"gabriel@empresa.co","password":"UnaClaveLarga2026"}'
```
También puedes usar la CLI dentro del contenedor (`railway ssh`):
`python -m app.cli create-admin --email gabriel@empresa.co --name "Gabriel"`.

**Para no gastar de más**:

- Usa siempre `DATABASE_URL` (red privada, sin coste de salida).
- `DATABASE_PUBLIC_URL` pasa por el proxy TCP y se factura como tráfico de salida. Úsala solo
  para conectarte desde tu equipo (psql, DBeaver o la CLI con `DATABASE_URL="<pública>"`).
- Los pools son pequeños (5+5 para la base principal y 2+2 para la lista de exclusión), de sobra
  para una réplica.
- Si algún día escalas a varias réplicas, añade PgBouncer y define `DB_PGBOUNCER=true`.

Referencias: [PostgreSQL en Railway](https://docs.railway.com/guides/postgresql) ·
[Pre-Deploy Command](https://docs.railway.com/deployments/pre-deploy-command)

---

## 4. Variables de entorno nuevas

| Variable | Por defecto | Para qué |
|---|---|---|
| `DATABASE_URL` | SQLite local | Base principal. Acepta `postgresql://` o `postgres://` y el backend la adapta a psycopg 3 |
| `OPTOUT_DATABASE_URL` | (vacía = misma base) | Conexión propia de la lista de exclusión |
| `DB_AUTO_MIGRATE` | `true` | Aplica `sql/postgres_schema.sql` al arrancar |
| `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` / `OPTOUT_DB_POOL_SIZE` | 5 / 5 / 2 | Tamaño de los pools |
| `DB_PGBOUNCER` | `false` | Desactiva sentencias preparadas (PgBouncer en modo transacción) |
| `AUTH_JWT_SECRET` | archivo `.auth_jwt_secret` | Firma de las sesiones. **Obligatoria en Railway** |
| `AUTH_TOKEN_TTL_MINUTES` | 480 | Duración de la sesión |
| `ALLOW_SELF_REGISTRATION` | `true` | Permite solicitar una cuenta (queda pendiente) |
| `PASSWORD_MIN_LENGTH` | 10 | Política de contraseñas (además: letras y números) |
| `LOGIN_MAX_ATTEMPTS` / `LOGIN_WINDOW_MINUTES` | 5 / 15 | Bloqueo temporal ante fuerza bruta |
| `OPTOUT_PUBLIC_UNSUBSCRIBE_ENABLED` | `false` | Activa el enlace público de baja (cuando existan las campañas) |
| `OPTOUT_TOKEN_SECRET` | derivado de `AUTH_JWT_SECRET` | Firma de los enlaces de baja |
| `MAX_OPTOUT_IMPORT_ROWS` | 20000 | Límite por importación |
| `UNSUBSCRIBE_TOKEN_TTL_DAYS` | 365 | Validez de los enlaces de baja (0 = sin caducidad) |
| `SUPPRESSION_WEBHOOK_SECRET` | (vacía = desactivado) | Webhook de bajas firmado con HMAC (módulo CRM) |
| `OPTOUT_ENFORCE_ON_INGEST` | `true` | La ingesta y el scraper consultan la lista de exclusión |
| `OPTOUT_BLOCK_COMPANY_DOMAINS` | `true` | Una baja con NIT bloquea el dominio corporativo de la empresa |
| `AUDIT_RETENTION_DAYS` | 1825 | Retención de `python -m app.cli audit-prune` |

Se aceptan también los nombres del antiguo CRM: `ALLOW_ACCESS_REQUESTS`, `PUBLIC_UNSUBSCRIBE_ENABLED`
y `UNSUBSCRIBE_TOKEN_SECRET`. El catálogo completo está en [`.env.example`](../.env.example) y el
módulo en [`CRM.md`](CRM.md).

---

## 5. Acceso y rutas

**Regla de oro**: sin `is_approved = true` **y** `is_active = true` no hay login ni uso de la API.

- **Login**: el login responde `403 PENDING_APPROVAL` o `403 ACCOUNT_DISABLED`, pero solo después de
  comprobar la contraseña, para no revelar qué correos existen.
- **Token**: con un token ya emitido, cada petición vuelve a comprobar el estado de la cuenta, así que
  desactivar una cuenta corta el acceso al instante.

| Acción | viewer | operator | admin |
|---|:-:|:-:|:-:|
| Ver contactos empresariales y lista de exclusión | ✅ | ✅ | ✅ |
| Crear/editar contactos, registrar exclusiones | | ✅ | ✅ |
| Eliminar contactos, importar o retirar exclusiones, re-sincronizar | | | ✅ |
| Aprobar, desactivar, cambiar roles, crear usuarios | | | ✅ |
| Panel de scraping (rutas existentes, si `ADMIN_API_KEY` está activa) | | ✅ | ✅ |

Errores: `{"detail": {"code": "PENDING_APPROVAL", "message": "…"}}`. El `code` es estable para que el
frontend pueda reaccionar a él.

### Autenticación — `/api/auth`
| Método | Ruta | Descripción |
|---|---|---|
| POST | `/register` | Solicitar cuenta → `202` pendiente de aprobación |
| POST | `/login` | Token Bearer (solo cuentas aprobadas y activas) |
| GET | `/me` | Usuario de la sesión |
| POST | `/change-password` | Cambia la contraseña y cierra las demás sesiones |
| POST | `/bootstrap-admin` | Primer admin (cabecera `X-Admin-Key`, solo si no hay ninguno) |

### Usuarios (solo admin) — `/api/users`
| Método | Ruta | Descripción |
|---|---|---|
| GET | `?status=pending\|active\|disabled&q=` | Listado (incluye el total de pendientes) |
| POST | `` | Crear usuario ya aprobado (genera contraseña temporal si no se envía) |
| POST | `/{id}/approve` | Aprobar (opcional `{"role":"operator"}`) |
| POST | `/{id}/deactivate` · `/{id}/activate` | Suspender o reactivar el acceso |
| PATCH | `/{id}` | Nombre o rol |
| POST | `/{id}/reset-password` | Contraseña temporal |
| DELETE | `/{id}` | Rechazar una solicitud **pendiente** (las aprobadas se desactivan) |

Se protege al último admin, y un admin no puede desactivarse ni quitarse el rol a sí mismo.

### Contactos empresariales — `/api/company-contacts`
| Método | Ruta | Descripción |
|---|---|---|
| GET | `?q=&marketing_status=&city=&industry=&country=&mine=&page=&sort=` | Listado paginado |
| POST | `` | Crear (`company_name` y correo o teléfono obligatorios) |
| GET / PATCH / DELETE | `/{id}` | Detalle, edición parcial y borrado (solo admin) |
| GET | `/{id}/marketing-eligibility` | `can_send` y motivo (`EMAIL_EXCLUDED`, `NIT_EXCLUDED`, …) |

### Lista de exclusión — `/api/optout`
| Método | Ruta | Quién | Descripción |
|---|---|---|---|
| GET | `` | viewer+ | Listado con búsqueda |
| POST | `` | operator+ | Registrar (`201` nuevo · `200` si ya estaba) |
| POST | `/import` · `/import/csv` | admin | Importación JSON o CSV (`,` o `;`, encabezados en español o inglés) |
| GET | `/check?email=&nit=` | usuario **o** `X-API-Key` | **`is_email_excluded`** |
| POST | `/check-batch` | usuario **o** `X-API-Key` | Separa una lista en `sendable`, `excluded` e `invalid` |
| DELETE | `/{id}?reason=` | admin | Retirar una exclusión con motivo obligatorio. El contacto sigue `unsubscribed` hasta que alguien lo reactive a mano |
| POST | `/resync` | admin | Re-aplicar toda la lista a los contactos |
| POST | `/webhook` | `X-API-Key` | Bajas desde n8n o un proveedor de correo (uno o `{"items":[…]}`) |
| POST | `/unsubscribe-link` | admin | Genera el enlace de baja y las cabeceras `List-Unsubscribe` |
| GET/POST | `/unsubscribe?token=` | público | Página de baja y baja en un clic (RFC 8058). Requiere `OPTOUT_PUBLIC_UNSUBSCRIBE_ENABLED=true` |

---

## 6. Preparado para el envío de correos

La página todavía no envía publicidad. Cuando lo haga, el módulo de envío solo tiene que hacer esto:

```python
from app.core.optout import is_email_excluded, check_emails
from app.database import optout_session

with optout_session() as odb:
    lote = check_emails(odb, destinatarios)   # lote.sendable / lote.excluded / lote.invalid
```

Otras opciones para el mismo filtro:

- **Por SQL**: leer solo de `public.v_marketing_sendable_contacts`.
- **Desde n8n**: llamar a `POST /api/optout/check-batch` con la `X-API-Key`.

Cada correo debe llevar el enlace de `POST /api/optout/unsubscribe-link` y las cabeceras
`List-Unsubscribe: <url>` y `List-Unsubscribe-Post: List-Unsubscribe=One-Click`. Las bajas entran
solas con `source = future_email_unsubscribe`.

Cumplimiento (Ley 1581 de 2012): la lista guarda cuándo declinó cada persona (`declined_at`) y por qué
canal (`source`, `campaign_ref`). Retirar a alguien exige un admin y un motivo, que queda en la terminal
de logs. Revisa los detalles con tu asesor legal.

---

## 7. Variantes opcionales

**Rol con permisos mínimos para la lista de exclusión** (misma base). Los triggers siguen
funcionando porque sus funciones son `SECURITY DEFINER`:

```sql
CREATE ROLE pt_optout_rw LOGIN PASSWORD 'clave-larga';
GRANT USAGE ON SCHEMA optout TO pt_optout_rw;
GRANT SELECT, INSERT, UPDATE, DELETE ON optout.excluded_contacts TO pt_optout_rw;
```

Después define en Railway:
`OPTOUT_DATABASE_URL=postgresql://pt_optout_rw:clave-larga@${{Postgres.PGHOST}}:${{Postgres.PGPORT}}/${{Postgres.PGDATABASE}}`

**Base separada en el mismo servidor** (opción B). No hay triggers entre bloques; la app propaga:

```sql
CREATE DATABASE publicity_optout;
```

Después define:
`OPTOUT_DATABASE_URL=postgresql://${{Postgres.PGUSER}}:${{Postgres.PGPASSWORD}}@${{Postgres.PGHOST}}:${{Postgres.PGPORT}}/publicity_optout`

---

## 8. Desarrollo local y pruebas

- Sin `DATABASE_URL`, todo funciona con SQLite (`contacts_storage.db`). Ahí la lista de exclusión es
  la tabla `excluded_contacts` y la propagación la hace la aplicación.
- Comandos útiles: `python -m app.cli db-status`, `python -m app.cli check-optout correo@empresa.co`.
- Pruebas:
  ```bash
  pytest                                                              # SQLite
  TEST_DATABASE_URL=postgresql://u:p@localhost/pt_test pytest         # PostgreSQL (borra esa base)
  TEST_DATABASE_URL=… TEST_OPTOUT_DATABASE_URL=postgresql://u:p@localhost/pt_optout pytest
  # además, migración real desde el esquema del antiguo CRM (borra esa base)
  TEST_DATABASE_URL=… TEST_CRM_SOURCE_URL=postgresql://u:p@localhost/crm_legacy_test pytest
  ```
  Con PostgreSQL, además se comprueba que los modelos y el SQL tienen las mismas columnas, que el
  script se puede aplicar dos veces y que los triggers funcionan sin pasar por la API.

**Siguiente paso recomendado:** cuando el esquema empiece a cambiar con frecuencia, pasar las
migraciones a Alembic, porque `CREATE TABLE IF NOT EXISTS` no añade columnas nuevas a tablas que
ya existen.
