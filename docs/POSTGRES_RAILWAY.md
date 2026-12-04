# PostgreSQL en Railway: usuarios registrados y lista de exclusión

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

## 3. Configuración en Railway (paso a paso)

1. **Añade PostgreSQL** al proyecto (Create → Database → PostgreSQL). Un solo servicio.
2. En el **servicio del backend**, ve a *Variables* y define:

   | Variable | Valor |
   |---|---|
   | `DATABASE_URL` | `${{Postgres.DATABASE_URL}}` (referencia; usa la red privada) |
   | `AUTH_JWT_SECRET` | cadena aleatoria larga (`openssl rand -base64 48`) |
   | `ADMIN_API_KEY` | cadena aleatoria (protege el panel de scraping y el bootstrap del admin) |
   | `WEBHOOK_API_KEY` | cadena aleatoria (n8n, Dify… y `POST /api/optout/webhook`) |
   | `CORS_ORIGINS` | URL pública del frontend, ej. `https://publicity-ton.up.railway.app` |
   | `PUBLIC_BASE_URL` | URL pública del backend (se usa en los enlaces de baja) |
   | `RAILPACK_PYTHON_VERSION` | `3.12` (opcional, fija la versión de Python) |

   No definas `OPTOUT_DATABASE_URL`: vacía significa misma base y esquema `optout`.
   El nombre `Postgres` de la referencia debe coincidir exactamente con el nombre del servicio.

3. En *Settings → Deploy* del backend:
   - **Custom Start Command**:
     `uvicorn app.main:app --host 0.0.0.0 --port $PORT --proxy-headers --forwarded-allow-ips '*'`
   - **Pre-Deploy Command**: `python -m app.cli db-init`. Aplica el script antes de cada despliegue
     y, si falla, el despliegue no sale. Si no lo configuras, el backend aplica el script al
     arrancar (`DB_AUTO_MIGRATE=true`). El script se puede repetir sin efectos y usa un bloqueo
     para que dos réplicas no lo apliquen a la vez.
   - **Healthcheck Path**: `/api/health` (comprueba ambas conexiones).

   Configúralo desde el panel. `railway.json` y `railway.toml` están en desuso en Railway y no deben
   crearse.

4. **Crea el primer administrador** (elige una opción):
   - Con la `ADMIN_API_KEY` (solo funciona mientras no exista ningún admin):
     ```bash
     curl -X POST https://TU-BACKEND/api/auth/bootstrap-admin \
       -H "X-Admin-Key: $ADMIN_API_KEY" -H "Content-Type: application/json" \
       -d '{"full_name":"Gabriel","email":"gabriel@empresa.co","password":"UnaClaveLarga2026"}'
     ```
   - Con la CLI dentro del contenedor (`railway ssh`):
     `python -m app.cli create-admin --email gabriel@empresa.co --name "Gabriel"`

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
  ```
  Con PostgreSQL, además se comprueba que los modelos y el SQL tienen las mismas columnas, que el
  script se puede aplicar dos veces y que los triggers funcionan sin pasar por la API.

**Siguiente paso recomendado:** cuando el esquema empiece a cambiar con frecuencia, pasar las
migraciones a Alembic, porque `CREATE TABLE IF NOT EXISTS` no añade columnas nuevas a tablas que
ya existen.
