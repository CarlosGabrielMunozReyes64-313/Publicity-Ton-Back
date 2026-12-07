-- =============================================================================
-- Publicity-Ton · Esquema PostgreSQL (Railway, un solo servicio PostgreSQL)
-- =============================================================================
--
-- Bloque 1 · esquema `public`  → usuarios registrados (app_users) y contactos
--                                empresariales gestionados en la app (company_contacts).
-- Bloque 2 · esquema `optout`  → lista global de exclusión publicitaria
--                                (optout.excluded_contacts): quienes declinaron
--                                recibir correos publicitarios.
--
-- Módulo CRM integrado (antes microservicio Node/Prisma "Publicity-Ton-CRM"):
--   · app_users        → reglas de aprobación y del último admin también en la base
--                        (trigger app_users_20_guard, equivalente a app_users_guard del CRM).
--   · company_contacts → lead_source y tags (campos del CRM).
--   · optout.excluded_contacts = unsubscribed_contacts del CRM: decline_reason,
--                        ip_address, user_agent, contact_id y teléfono opcional.
--   · audit_events     → bitácora de auditoría (solo inserción).
--
-- El script es IDEMPOTENTE: se puede ejecutar en cada despliegue sin perder datos
-- (CREATE ... IF NOT EXISTS, CREATE OR REPLACE FUNCTION y DROP/CREATE TRIGGER).
-- No necesita extensiones: gen_random_uuid() viene incluido desde PostgreSQL 13.
--
-- Ejecución manual (todo de una vez, en una sola transacción):
--   psql "$DATABASE_PUBLIC_URL" -v ON_ERROR_STOP=1 -1 -f sql/postgres_schema.sql
--
-- El backend (app/database.py → init_db / `python -m app.cli db-init`) lo aplica por
-- secciones. Cada sección empieza con una línea `-- @section <nombre>`:
--   common  → funciones auxiliares (se crean en cada base usada)
--   app     → bloque 1 (DATABASE_URL)
--   optout  → bloque 2 (OPTOUT_DATABASE_URL; por defecto la misma base)
--   link    → triggers que unen ambos bloques. Solo se aplica si los dos bloques
--             viven en la MISMA base de datos: PostgreSQL no permite triggers entre
--             bases distintas. Si los separas, el backend hace la misma propagación
--             desde Python (app/core/optout.py).
-- =============================================================================


-- @section common
-- -----------------------------------------------------------------------------
-- Funciones auxiliares de normalización (inmutables, sin acceso a tablas)
-- -----------------------------------------------------------------------------

-- Correo normalizado: sin espacios a los lados y en minúsculas ('' → NULL).
CREATE OR REPLACE FUNCTION public.pt_normalize_email(raw text)
RETURNS text
LANGUAGE sql IMMUTABLE
AS $$
  SELECT NULLIF(lower(btrim(raw)), '')
$$;

-- NIT limpio: sin espacios, puntos, comas ni guiones bajos y en mayúsculas.
-- '900.123.456-7' → '900123456-7'
CREATE OR REPLACE FUNCTION public.pt_clean_nit(raw text)
RETURNS text
LANGUAGE sql IMMUTABLE
AS $$
  SELECT NULLIF(upper(regexp_replace(coalesce(raw, ''), '[\s.,_]', '', 'g')), '')
$$;

-- Base del NIT (sin dígito de verificación): '900123456-7' → '900123456'.
-- Es la forma canónica que se guarda y con la que se cruzan ambas tablas.
CREATE OR REPLACE FUNCTION public.pt_nit_base(raw text)
RETURNS text
LANGUAGE sql IMMUTABLE
AS $$
  SELECT CASE
           WHEN public.pt_clean_nit(raw) ~ '^[0-9]+-[0-9]$'
             THEN split_part(public.pt_clean_nit(raw), '-', 1)
           ELSE public.pt_clean_nit(raw)
         END
$$;

-- Dígito de verificación del NIT colombiano (algoritmo módulo 11 de la DIAN).
-- pt_nit_check_digit('800197268') = 4
CREATE OR REPLACE FUNCTION public.pt_nit_check_digit(base text)
RETURNS smallint
LANGUAGE plpgsql IMMUTABLE STRICT
AS $$
DECLARE
  weights constant int[] := ARRAY[3, 7, 13, 17, 19, 23, 29, 37, 41, 43, 47, 53, 59, 67, 71];
  total   int := 0;
  n       int := length(base);
BEGIN
  IF base !~ '^[0-9]{1,15}$' THEN
    RETURN NULL;
  END IF;
  FOR i IN 1..n LOOP
    -- El peso 3 corresponde al último dígito, el 7 al penúltimo, etc.
    total := total + substr(base, n - i + 1, 1)::int * weights[i];
  END LOOP;
  total := total % 11;
  RETURN CASE WHEN total < 2 THEN total ELSE 11 - total END;
END
$$;


-- Clave de comparación de teléfonos: los últimos 10 dígitos ('+57 300 123 4567' y
-- '3001234567' → '3001234567'). Menos de 7 dígitos → NULL.
CREATE OR REPLACE FUNCTION public.pt_phone_key(raw text)
RETURNS text
LANGUAGE sql IMMUTABLE
AS $$
  SELECT CASE
           WHEN length(regexp_replace(coalesce(raw, ''), '\D', '', 'g')) >= 7
             THEN right(regexp_replace(raw, '\D', '', 'g'), 10)
         END
$$;

-- Modo mantenimiento (solo CLI y tareas internas): SET LOCAL publicity_ton.maintenance = 'on'.
-- Permite crear administradores sin aprobador y depurar la bitácora de auditoría.
CREATE OR REPLACE FUNCTION public.pt_maintenance_mode()
RETURNS boolean
LANGUAGE sql STABLE
AS $$
  SELECT coalesce(current_setting('publicity_ton.maintenance', true), '') = 'on'
$$;


-- @section app
-- =============================================================================
-- BLOQUE 1 · Usuarios registrados y gestión de datos de la página (esquema public)
-- =============================================================================

-- -----------------------------------------------------------------------------
-- app_users: cuentas de la página. Nadie entra hasta que un admin la aprueba.
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.app_users (
  id             uuid         PRIMARY KEY DEFAULT gen_random_uuid(),
  full_name      varchar(150) NOT NULL,
  email          varchar(254) NOT NULL,
  password_hash  varchar(255) NOT NULL,                 -- Argon2id (nunca la contraseña)
  role           varchar(16)  NOT NULL DEFAULT 'viewer',
  is_approved    boolean      NOT NULL DEFAULT false,   -- solo un admin lo pasa a true
  is_active      boolean      NOT NULL DEFAULT true,    -- false = acceso suspendido
  approved_by    uuid         NULL REFERENCES public.app_users (id) ON DELETE SET NULL,
  approved_at    timestamptz  NULL,
  token_version  integer      NOT NULL DEFAULT 0,       -- +1 invalida las sesiones abiertas
  last_login_at  timestamptz  NULL,
  created_at     timestamptz  NOT NULL DEFAULT now(),
  updated_at     timestamptz  NOT NULL DEFAULT now(),
  CONSTRAINT uq_app_users_email     UNIQUE (email),
  CONSTRAINT ck_app_users_role      CHECK (role IN ('admin', 'operator', 'viewer')),
  CONSTRAINT ck_app_users_email     CHECK (email ~ '^[^@\s]+@[^@\s]+\.[^@\s]+$'),
  CONSTRAINT ck_app_users_name      CHECK (btrim(full_name) <> ''),
  CONSTRAINT ck_app_users_approval  CHECK (NOT is_approved OR approved_at IS NOT NULL)
);

COMMENT ON TABLE  public.app_users IS 'Usuarios registrados en la página. Acceso solo con is_approved = true e is_active = true.';
COMMENT ON COLUMN public.app_users.role IS 'admin: gestiona usuarios y todo lo demás · operator: crea/edita contactos y exclusiones · viewer: solo lectura';
COMMENT ON COLUMN public.app_users.token_version IS 'Se incrementa al desactivar, cambiar o restablecer la contraseña: invalida los tokens emitidos antes.';

-- Solicitudes pendientes de aprobación (las consulta el panel del admin)
CREATE INDEX IF NOT EXISTS ix_app_users_pending
  ON public.app_users (created_at)
  WHERE NOT is_approved;

-- Administradores habilitados (protección del último admin)
CREATE INDEX IF NOT EXISTS ix_app_users_enabled_role
  ON public.app_users (role)
  WHERE is_approved AND is_active;

CREATE OR REPLACE FUNCTION public.app_users_before_write()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
  NEW.email     := public.pt_normalize_email(NEW.email);
  NEW.full_name := btrim(NEW.full_name);

  -- Coherencia de la aprobación
  IF NEW.is_approved AND NEW.approved_at IS NULL THEN
    NEW.approved_at := now();
  ELSIF NOT NEW.is_approved THEN
    NEW.approved_at := NULL;
    NEW.approved_by := NULL;
  END IF;

  IF TG_OP = 'UPDATE' THEN
    NEW.updated_at := now();
  END IF;
  RETURN NEW;
END
$$;

DROP TRIGGER IF EXISTS app_users_10_before_write ON public.app_users;
CREATE TRIGGER app_users_10_before_write
  BEFORE INSERT OR UPDATE ON public.app_users
  FOR EACH ROW EXECUTE FUNCTION public.app_users_before_write();

-- Nadie se aprueba a sí mismo (regla del CRM)
DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
     WHERE conname = 'ck_app_users_no_self_approval' AND conrelid = 'public.app_users'::regclass
  ) THEN
    ALTER TABLE public.app_users
      ADD CONSTRAINT ck_app_users_no_self_approval CHECK (approved_by IS NULL OR approved_by <> id);
  END IF;
END
$$;

-- Reglas del CRM aplicadas por la propia base (ni un script ni una consulta manual las salta):
--   · is_approved solo pasa a true con approved_by = un admin aprobado y activo.
--     Excepción: el primer admin (arranque) o el modo mantenimiento de la CLI.
--   · approved_by / approved_at de una aprobación existente no se reescriben (salvo en modo
--     mantenimiento: lo usa `python -m app.cli crm-import` para conservar la auditoría original).
--   · No se puede eliminar, desactivar, desaprobar ni degradar al último admin activo.
CREATE OR REPLACE FUNCTION public.app_users_guard()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
  approver  record;
  was_admin boolean;
  is_admin  boolean;
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF OLD.role = 'admin' AND OLD.is_approved AND OLD.is_active THEN
      PERFORM pg_advisory_xact_lock(hashtext('publicity_ton.app_users_admins'));
      IF NOT EXISTS (
        SELECT 1 FROM public.app_users
         WHERE id <> OLD.id AND role = 'admin' AND is_approved AND is_active
      ) THEN
        RAISE EXCEPTION 'No se puede eliminar al último administrador activo'
          USING ERRCODE = 'restrict_violation', CONSTRAINT = 'ck_app_users_last_admin';
      END IF;
    END IF;
    RETURN OLD;
  END IF;

  IF NEW.is_approved AND (TG_OP = 'INSERT' OR NOT OLD.is_approved) THEN
    -- Aprobación nueva
    IF NEW.approved_by IS NULL THEN
      IF NOT public.pt_maintenance_mode() THEN
        PERFORM pg_advisory_xact_lock(hashtext('publicity_ton.app_users_admins'));
        IF NEW.role <> 'admin' OR EXISTS (
          SELECT 1 FROM public.app_users
           WHERE role = 'admin' AND is_approved AND is_active AND id <> NEW.id
        ) THEN
          RAISE EXCEPTION 'approved_by es obligatorio: solo un administrador aprobado y activo puede aprobar cuentas'
            USING ERRCODE = 'insufficient_privilege', CONSTRAINT = 'ck_app_users_approver';
        END IF;
      END IF;
    ELSE
      SELECT role, is_approved, is_active INTO approver FROM public.app_users WHERE id = NEW.approved_by;
      IF NOT FOUND OR approver.role <> 'admin' OR NOT approver.is_approved OR NOT approver.is_active THEN
        RAISE EXCEPTION 'Solo un administrador aprobado y activo puede aprobar cuentas'
          USING ERRCODE = 'insufficient_privilege', CONSTRAINT = 'ck_app_users_approver';
      END IF;
    END IF;
  ELSIF TG_OP = 'UPDATE' AND OLD.is_approved AND NEW.is_approved AND NOT public.pt_maintenance_mode()
        AND (NEW.approved_by IS DISTINCT FROM OLD.approved_by OR NEW.approved_at IS DISTINCT FROM OLD.approved_at) THEN
    -- Los datos de auditoría de una aprobación existente no se reescriben. Única excepción:
    -- el aprobador fue eliminado (ON DELETE SET NULL de la clave foránea).
    IF NOT (NEW.approved_by IS NULL AND OLD.approved_by IS NOT NULL
            AND NOT EXISTS (SELECT 1 FROM public.app_users WHERE id = OLD.approved_by)) THEN
      NEW.approved_by := OLD.approved_by;
    END IF;
    NEW.approved_at := OLD.approved_at;
  END IF;

  IF TG_OP = 'UPDATE' THEN
    was_admin := OLD.role = 'admin' AND OLD.is_approved AND OLD.is_active;
    is_admin  := NEW.role = 'admin' AND NEW.is_approved AND NEW.is_active;
    IF was_admin AND NOT is_admin THEN
      PERFORM pg_advisory_xact_lock(hashtext('publicity_ton.app_users_admins'));
      IF NOT EXISTS (
        SELECT 1 FROM public.app_users
         WHERE id <> OLD.id AND role = 'admin' AND is_approved AND is_active
      ) THEN
        RAISE EXCEPTION 'Operación rechazada: % es el último administrador activo', OLD.email
          USING ERRCODE = 'restrict_violation', CONSTRAINT = 'ck_app_users_last_admin';
      END IF;
    END IF;
  END IF;

  RETURN NEW;
END
$$;

-- "20_" garantiza que se ejecuta DESPUÉS de la normalización ("10_")
DROP TRIGGER IF EXISTS app_users_20_guard ON public.app_users;
CREATE TRIGGER app_users_20_guard
  BEFORE INSERT OR UPDATE OR DELETE ON public.app_users
  FOR EACH ROW EXECUTE FUNCTION public.app_users_guard();


-- -----------------------------------------------------------------------------
-- company_contacts: empresas/contactos gestionados en la app (una fila por NIT)
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.company_contacts (
  id                uuid          PRIMARY KEY DEFAULT gen_random_uuid(),
  company_name      varchar(200)  NOT NULL,              -- nombre / razón social
  nit               varchar(20)   NULL,                  -- base del NIT, sin DV (único)
  nit_dv            smallint      NULL,                  -- dígito de verificación (DIAN)
  corporate_email   varchar(254)  NULL,                  -- correo de la empresa (minúsculas)
  phone_number      varchar(20)   NULL,                  -- teléfono principal
  secondary_phone   varchar(20)   NULL,
  contact_name      varchar(150)  NULL,
  role_title        varchar(120)  NULL,                  -- cargo del contacto
  industry          varchar(120)  NULL,
  city              varchar(120)  NULL,
  country           varchar(2)    NOT NULL DEFAULT 'CO', -- ISO 3166-1 alfa-2
  website           varchar(2048) NULL,
  notes             text          NULL,
  marketing_status  varchar(16)   NOT NULL DEFAULT 'active',
  lead_source       varchar(30)   NOT NULL DEFAULT 'MANUAL',  -- origen del lead (CRM)
  tags              jsonb         NOT NULL DEFAULT '[]'::jsonb, -- etiquetas en minúsculas (CRM)
  created_by        uuid          NULL REFERENCES public.app_users (id) ON DELETE SET NULL,
  updated_by        uuid          NULL REFERENCES public.app_users (id) ON DELETE SET NULL,
  created_at        timestamptz   NOT NULL DEFAULT now(),
  updated_at        timestamptz   NOT NULL DEFAULT now(),
  CONSTRAINT uq_company_contacts_nit      UNIQUE (nit),
  CONSTRAINT ck_company_contacts_status   CHECK (marketing_status IN ('active', 'unsubscribed', 'bounced')),
  CONSTRAINT ck_company_contacts_name     CHECK (btrim(company_name) <> ''),
  CONSTRAINT ck_company_contacts_country  CHECK (country ~ '^[A-Z]{2}$'),
  CONSTRAINT ck_company_contacts_nit      CHECK (nit IS NULL OR nit ~ '^[0-9A-Z-]{3,20}$'),
  CONSTRAINT ck_company_contacts_nit_dv   CHECK (nit_dv IS NULL OR nit_dv BETWEEN 0 AND 9),
  CONSTRAINT ck_company_contacts_email    CHECK (corporate_email IS NULL OR corporate_email ~ '^[^@\s]+@[^@\s]+\.[^@\s]+$'),
  CONSTRAINT ck_company_contacts_channel  CHECK (corporate_email IS NOT NULL OR phone_number IS NOT NULL),
  CONSTRAINT ck_company_contacts_lead_source CHECK (lead_source IN
    ('MANUAL', 'WEB_FORM', 'CSV_IMPORT', 'SCRAPING', 'API', 'REFERRAL', 'EVENT', 'OTHER')),
  CONSTRAINT ck_company_contacts_tags     CHECK (jsonb_typeof(tags) = 'array' AND jsonb_array_length(tags) <= 50)
);

-- Actualización desde versiones anteriores (columnas del CRM)
ALTER TABLE public.company_contacts ADD COLUMN IF NOT EXISTS lead_source varchar(30) NOT NULL DEFAULT 'MANUAL';
ALTER TABLE public.company_contacts ADD COLUMN IF NOT EXISTS tags jsonb NOT NULL DEFAULT '[]'::jsonb;
DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
     WHERE conname = 'ck_company_contacts_lead_source' AND conrelid = 'public.company_contacts'::regclass
  ) THEN
    ALTER TABLE public.company_contacts ADD CONSTRAINT ck_company_contacts_lead_source CHECK (lead_source IN
      ('MANUAL', 'WEB_FORM', 'CSV_IMPORT', 'SCRAPING', 'API', 'REFERRAL', 'EVENT', 'OTHER'));
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
     WHERE conname = 'ck_company_contacts_tags' AND conrelid = 'public.company_contacts'::regclass
  ) THEN
    ALTER TABLE public.company_contacts ADD CONSTRAINT ck_company_contacts_tags
      CHECK (jsonb_typeof(tags) = 'array' AND jsonb_array_length(tags) <= 50);
  END IF;
END
$$;

COMMENT ON COLUMN public.company_contacts.lead_source IS 'MANUAL, WEB_FORM, CSV_IMPORT, SCRAPING, API, REFERRAL, EVENT u OTHER (módulo CRM).';
COMMENT ON COLUMN public.company_contacts.tags IS 'Etiquetas (arreglo JSON de textos en minúsculas, sin repetir, máximo 50).';

COMMENT ON TABLE  public.company_contacts IS 'Empresas y contactos gestionados por los usuarios aprobados.';
COMMENT ON COLUMN public.company_contacts.marketing_status IS 'active: se le puede escribir · unsubscribed: declinó (lista optout) · bounced: el correo rebota';
COMMENT ON COLUMN public.company_contacts.nit IS 'Base del NIT sin puntos ni dígito de verificación. Clave natural de la empresa.';

-- uq_company_contacts_nit ya crea el índice único del NIT.
CREATE INDEX IF NOT EXISTS ix_company_contacts_email
  ON public.company_contacts (corporate_email)
  WHERE corporate_email IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_company_contacts_status
  ON public.company_contacts (marketing_status);
CREATE INDEX IF NOT EXISTS ix_company_contacts_created_by
  ON public.company_contacts (created_by);
CREATE INDEX IF NOT EXISTS ix_company_contacts_created_at
  ON public.company_contacts (created_at DESC);
CREATE INDEX IF NOT EXISTS ix_company_contacts_company_lower
  ON public.company_contacts (lower(company_name));
CREATE INDEX IF NOT EXISTS ix_company_contacts_lead_source
  ON public.company_contacts (lead_source);
CREATE INDEX IF NOT EXISTS ix_company_contacts_tags
  ON public.company_contacts USING gin (tags);

CREATE OR REPLACE FUNCTION public.company_contacts_before_write()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
  cleaned   text;
  given_dv  smallint;
  expected  smallint;
BEGIN
  NEW.company_name    := btrim(NEW.company_name);
  NEW.corporate_email := public.pt_normalize_email(NEW.corporate_email);
  NEW.country         := upper(coalesce(NULLIF(btrim(NEW.country), ''), 'CO'));
  NEW.lead_source     := upper(coalesce(NULLIF(btrim(NEW.lead_source), ''), 'MANUAL'));
  NEW.tags := coalesce(
    (SELECT jsonb_agg(t ORDER BY t)
       FROM (SELECT DISTINCT lower(btrim(value)) AS t
               FROM jsonb_array_elements_text(
                      CASE WHEN jsonb_typeof(NEW.tags) = 'array' THEN NEW.tags ELSE '[]'::jsonb END)
              WHERE btrim(value) <> '') AS cleaned),
    '[]'::jsonb);

  -- NIT: se guarda la base y el DV por separado ('900.123.456-7' → '900123456' + 7)
  cleaned := public.pt_clean_nit(NEW.nit);
  IF cleaned ~ '^[0-9]+-[0-9]$' THEN
    given_dv := split_part(cleaned, '-', 2)::smallint;
    cleaned  := split_part(cleaned, '-', 1);
  END IF;
  NEW.nit := cleaned;

  IF NEW.nit IS NULL THEN
    NEW.nit_dv := NULL;
  ELSIF NEW.country = 'CO' AND NEW.nit ~ '^[0-9]{3,15}$' THEN
    expected := public.pt_nit_check_digit(NEW.nit);
    IF given_dv IS NOT NULL AND given_dv <> expected THEN
      RAISE EXCEPTION 'NIT %-% inválido: el dígito de verificación debería ser %', NEW.nit, given_dv, expected
        USING ERRCODE = 'check_violation', CONSTRAINT = 'ck_company_contacts_nit_dv';
    END IF;
    NEW.nit_dv := expected;
  ELSE
    -- Identificación tributaria extranjera: se conserva el DV escrito, sin validarlo
    NEW.nit_dv := coalesce(given_dv, NEW.nit_dv);
  END IF;

  IF TG_OP = 'UPDATE' THEN
    NEW.updated_at := now();
  END IF;
  RETURN NEW;
END
$$;

DROP TRIGGER IF EXISTS company_contacts_10_before_write ON public.company_contacts;
CREATE TRIGGER company_contacts_10_before_write
  BEFORE INSERT OR UPDATE ON public.company_contacts
  FOR EACH ROW EXECUTE FUNCTION public.company_contacts_before_write();


-- -----------------------------------------------------------------------------
-- audit_events: bitácora de auditoría del CRM (solo inserción)
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.audit_events (
  id           bigint        GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
  occurred_at  timestamptz   NOT NULL DEFAULT now(),
  actor_type   varchar(20)   NOT NULL,                 -- quién: usuario, clave, enlace, sistema…
  actor_id     uuid          NULL,                     -- app_users.id (sin FK: el historial se conserva)
  actor_label  varchar(254)  NULL,                     -- correo del usuario o descripción
  action       varchar(60)   NOT NULL,                 -- user.approve, suppression.create, ingest.blocked…
  entity_type  varchar(40)   NULL,
  entity_id    varchar(64)   NULL,
  summary      varchar(500)  NULL,
  details      jsonb         NULL,
  ip_address   varchar(45)   NULL,
  user_agent   varchar(512)  NULL,
  request_id   varchar(64)   NULL,
  CONSTRAINT ck_audit_events_actor_type CHECK (actor_type IN
    ('user', 'admin_key', 'webhook_key', 'signed_webhook', 'unsubscribe_link', 'system', 'cli'))
);

COMMENT ON TABLE public.audit_events IS 'Bitácora de auditoría: aprobaciones, roles, bajas, importaciones y contactos bloqueados por la lista de exclusión.';

CREATE INDEX IF NOT EXISTS ix_audit_events_occurred_at ON public.audit_events (occurred_at DESC);
CREATE INDEX IF NOT EXISTS ix_audit_events_action      ON public.audit_events (action);
CREATE INDEX IF NOT EXISTS ix_audit_events_entity      ON public.audit_events (entity_type, entity_id);
CREATE INDEX IF NOT EXISTS ix_audit_events_actor       ON public.audit_events (actor_id) WHERE actor_id IS NOT NULL;

CREATE OR REPLACE FUNCTION public.audit_events_append_only()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
  IF public.pt_maintenance_mode() THEN
    RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
  END IF;
  RAISE EXCEPTION 'La bitácora de auditoría no se modifica ni se borra'
    USING ERRCODE = 'restrict_violation', CONSTRAINT = 'ck_audit_events_append_only';
END
$$;

DROP TRIGGER IF EXISTS audit_events_10_append_only ON public.audit_events;
CREATE TRIGGER audit_events_10_append_only
  BEFORE UPDATE OR DELETE ON public.audit_events
  FOR EACH ROW EXECUTE FUNCTION public.audit_events_append_only();


-- @section optout
-- =============================================================================
-- BLOQUE 2 · Lista global de exclusión publicitaria (esquema optout)
-- =============================================================================
CREATE SCHEMA IF NOT EXISTS optout;
COMMENT ON SCHEMA optout IS 'Lista global de exclusión: quienes declinaron recibir correos publicitarios (Ley 1581 de 2012).';

CREATE TABLE IF NOT EXISTS optout.excluded_contacts (
  id             uuid          PRIMARY KEY DEFAULT gen_random_uuid(),
  email          varchar(254)  NOT NULL,                -- minúsculas, único
  nit            varchar(20)   NULL,                    -- si se indica, excluye a TODA la empresa
  reason         varchar(500)  NULL,
  source         varchar(32)   NOT NULL DEFAULT 'manual',
  campaign_ref   varchar(120)  NULL,                    -- campaña o envío que originó la baja
  declined_at    timestamptz   NOT NULL DEFAULT now(),  -- cuándo declinó el titular
  notes          text          NULL,
  registered_by  uuid          NULL,                    -- app_users.id (sin FK: puede vivir en otra base)
  created_at     timestamptz   NOT NULL DEFAULT now(),
  updated_at     timestamptz   NOT NULL DEFAULT now(),
  CONSTRAINT uq_excluded_contacts_email  UNIQUE (email),
  CONSTRAINT ck_excluded_contacts_source CHECK (source IN ('manual', 'import', 'future_email_unsubscribe', 'webhook')),
  CONSTRAINT ck_excluded_contacts_email  CHECK (email ~ '^[^@\s]+@[^@\s]+\.[^@\s]+$'),
  CONSTRAINT ck_excluded_contacts_nit    CHECK (nit IS NULL OR nit ~ '^[0-9A-Z-]{3,20}$')
);

-- Columnas del CRM (unsubscribed_contacts) y teléfono opcional para la ingesta
ALTER TABLE optout.excluded_contacts ADD COLUMN IF NOT EXISTS decline_reason varchar(30)  NULL;  -- NO_INTERESA…
ALTER TABLE optout.excluded_contacts ADD COLUMN IF NOT EXISTS phone          varchar(20)  NULL;  -- también bloquea este teléfono
ALTER TABLE optout.excluded_contacts ADD COLUMN IF NOT EXISTS phone_key      varchar(15)  NULL;  -- últimos 10 dígitos
ALTER TABLE optout.excluded_contacts ADD COLUMN IF NOT EXISTS contact_id     uuid         NULL;  -- company_contacts.id (sin FK)
ALTER TABLE optout.excluded_contacts ADD COLUMN IF NOT EXISTS ip_address     varchar(45)  NULL;  -- prueba legal de la baja
ALTER TABLE optout.excluded_contacts ADD COLUMN IF NOT EXISTS user_agent     varchar(512) NULL;
DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
     WHERE conname = 'ck_excluded_contacts_decline_reason' AND conrelid = 'optout.excluded_contacts'::regclass
  ) THEN
    ALTER TABLE optout.excluded_contacts ADD CONSTRAINT ck_excluded_contacts_decline_reason
      CHECK (decline_reason IS NULL OR decline_reason IN ('NO_INTERESA', 'CORREO_INCORRECTO', 'SPAM', 'OTRO'));
  END IF;
END
$$;

COMMENT ON TABLE  optout.excluded_contacts IS 'Correos (y opcionalmente NIT) que no deben recibir publicidad. Se consulta antes de cualquier envío.';
COMMENT ON COLUMN optout.excluded_contacts.decline_reason IS 'Motivo codificado del CRM: NO_INTERESA, CORREO_INCORRECTO, SPAM u OTRO.';
COMMENT ON COLUMN optout.excluded_contacts.phone IS 'Opcional: la ingesta (webhook y scraper) también bloquea este teléfono.';
COMMENT ON COLUMN optout.excluded_contacts.ip_address IS 'IP desde la que se registró la baja (auditoría legal, Ley 1581 de 2012).';
COMMENT ON COLUMN optout.excluded_contacts.source IS 'manual · import · future_email_unsubscribe (enlace de baja de un correo) · webhook (n8n, proveedor de correo)';

-- uq_excluded_contacts_email ya crea el índice único del correo.
CREATE INDEX IF NOT EXISTS ix_excluded_contacts_nit
  ON optout.excluded_contacts (nit)
  WHERE nit IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_excluded_contacts_declined_at
  ON optout.excluded_contacts (declined_at DESC);
CREATE INDEX IF NOT EXISTS ix_excluded_contacts_source
  ON optout.excluded_contacts (source);
CREATE INDEX IF NOT EXISTS ix_excluded_contacts_phone_key
  ON optout.excluded_contacts (phone_key)
  WHERE phone_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_excluded_contacts_contact_id
  ON optout.excluded_contacts (contact_id)
  WHERE contact_id IS NOT NULL;

CREATE OR REPLACE FUNCTION optout.excluded_contacts_before_write()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
  NEW.email          := public.pt_normalize_email(NEW.email);
  NEW.nit            := public.pt_nit_base(NEW.nit);
  NEW.phone          := NULLIF(btrim(NEW.phone), '');
  NEW.phone_key      := public.pt_phone_key(NEW.phone);
  NEW.decline_reason := NULLIF(upper(btrim(NEW.decline_reason)), '');
  NEW.campaign_ref   := NULLIF(btrim(NEW.campaign_ref), '');
  NEW.ip_address     := left(NEW.ip_address, 45);
  NEW.user_agent     := left(NEW.user_agent, 512);
  IF TG_OP = 'UPDATE' THEN
    NEW.updated_at := now();
  END IF;
  RETURN NEW;
END
$$;

DROP TRIGGER IF EXISTS excluded_contacts_10_before_write ON optout.excluded_contacts;
CREATE TRIGGER excluded_contacts_10_before_write
  BEFORE INSERT OR UPDATE ON optout.excluded_contacts
  FOR EACH ROW EXECUTE FUNCTION optout.excluded_contacts_before_write();

-- Consulta principal para el futuro envío de correos: ¿este correo declinó?
--   SELECT optout.is_email_excluded('Ventas@Empresa.com');
CREATE OR REPLACE FUNCTION optout.is_email_excluded(p_email text)
RETURNS boolean
LANGUAGE sql STABLE
AS $$
  SELECT EXISTS (
    SELECT 1 FROM optout.excluded_contacts
     WHERE email = public.pt_normalize_email(p_email)
  )
$$;

-- Variante que además bloquea por NIT (empresa completa excluida)
CREATE OR REPLACE FUNCTION optout.is_contact_excluded(p_email text, p_nit text)
RETURNS boolean
LANGUAGE sql STABLE
AS $$
  SELECT EXISTS (
    SELECT 1 FROM optout.excluded_contacts e
     WHERE e.email = public.pt_normalize_email(p_email)
        OR (public.pt_nit_base(p_nit) IS NOT NULL AND e.nit = public.pt_nit_base(p_nit))
  )
$$;

-- ¿Este teléfono pidió no ser contactado? (compara los últimos 10 dígitos)
CREATE OR REPLACE FUNCTION optout.is_phone_excluded(p_phone text)
RETURNS boolean
LANGUAGE sql STABLE
AS $$
  SELECT public.pt_phone_key(p_phone) IS NOT NULL AND EXISTS (
    SELECT 1 FROM optout.excluded_contacts
     WHERE phone_key = public.pt_phone_key(p_phone)
  )
$$;


-- @section link
-- =============================================================================
-- UNIÓN DE LOS DOS BLOQUES (solo cuando viven en la misma base de datos)
-- =============================================================================
-- Las funciones son SECURITY DEFINER con search_path fijo: así funcionan aunque
-- más adelante separes permisos por rol (por ejemplo, un rol que solo escribe en
-- el esquema optout seguirá marcando los contactos de public).

-- 1) Al registrar una exclusión → los contactos con ese correo (o ese NIT) quedan
--    marcados como 'unsubscribed' automáticamente.
CREATE OR REPLACE FUNCTION optout.propagate_exclusion()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  UPDATE public.company_contacts c
     SET marketing_status = 'unsubscribed'
   WHERE c.marketing_status <> 'unsubscribed'
     AND (c.corporate_email = NEW.email
          OR (NEW.nit IS NOT NULL AND c.nit = NEW.nit));
  RETURN NULL;
END
$$;

DROP TRIGGER IF EXISTS excluded_contacts_90_propagate ON optout.excluded_contacts;
CREATE TRIGGER excluded_contacts_90_propagate
  AFTER INSERT OR UPDATE OF email, nit ON optout.excluded_contacts
  FOR EACH ROW EXECUTE FUNCTION optout.propagate_exclusion();

-- 2) Al crear o editar un contacto cuyo correo/NIT está excluido → se guarda como
--    'unsubscribed'. Si alguien intenta reactivarlo a 'active', se rechaza.
CREATE OR REPLACE FUNCTION optout.enforce_company_contact()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  excluded boolean;
BEGIN
  SELECT EXISTS (
    SELECT 1 FROM optout.excluded_contacts e
     WHERE (NEW.corporate_email IS NOT NULL AND e.email = NEW.corporate_email)
        OR (NEW.nit IS NOT NULL AND e.nit = NEW.nit)
  ) INTO excluded;

  IF NOT excluded THEN
    RETURN NEW;
  END IF;

  IF TG_OP = 'UPDATE' AND NEW.marketing_status = 'active' AND OLD.marketing_status <> 'active' THEN
    RAISE EXCEPTION 'El contacto % está en la lista de exclusión publicitaria y no puede reactivarse',
                    coalesce(NEW.corporate_email, NEW.nit)
      USING ERRCODE = 'check_violation',
            CONSTRAINT = 'ck_company_contacts_optout',
            HINT = 'Solo un admin puede retirar la exclusión, y únicamente si el titular volvió a autorizar.';
  END IF;

  NEW.marketing_status := 'unsubscribed';
  RETURN NEW;
END
$$;

-- El nombre "20_" garantiza que se ejecuta DESPUÉS de la normalización ("10_")
DROP TRIGGER IF EXISTS company_contacts_20_optout ON public.company_contacts;
CREATE TRIGGER company_contacts_20_optout
  BEFORE INSERT OR UPDATE ON public.company_contacts
  FOR EACH ROW EXECUTE FUNCTION optout.enforce_company_contact();

-- 3) Re-sincronización completa (también la usa POST /api/optout/resync).
CREATE OR REPLACE FUNCTION optout.resync_company_contacts()
RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
  affected integer;
BEGIN
  UPDATE public.company_contacts c
     SET marketing_status = 'unsubscribed'
   WHERE c.marketing_status <> 'unsubscribed'
     AND EXISTS (
       SELECT 1 FROM optout.excluded_contacts e
        WHERE e.email = c.corporate_email
           OR (e.nit IS NOT NULL AND e.nit = c.nit)
     );
  GET DIAGNOSTICS affected = ROW_COUNT;
  RETURN affected;
END
$$;

SELECT optout.resync_company_contacts();

-- 3b) La baja queda enlazada con el contacto empresarial que tenga ese correo (como en el CRM)
CREATE OR REPLACE FUNCTION optout.link_exclusion_contact()
RETURNS trigger
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
  IF NEW.contact_id IS NULL THEN
    SELECT c.id INTO NEW.contact_id
      FROM public.company_contacts c
     WHERE c.corporate_email = NEW.email
     ORDER BY c.created_at
     LIMIT 1;
  END IF;
  RETURN NEW;
END
$$;

DROP TRIGGER IF EXISTS excluded_contacts_20_link_contact ON optout.excluded_contacts;
CREATE TRIGGER excluded_contacts_20_link_contact
  BEFORE INSERT OR UPDATE OF email ON optout.excluded_contacts
  FOR EACH ROW EXECUTE FUNCTION optout.link_exclusion_contact();

-- 3c) Equivalente SQL de canSendMarketingEmail del CRM: true solo si existe un contacto
--     'active' con ese correo y ni el correo ni el NIT de su empresa están excluidos.
CREATE OR REPLACE FUNCTION public.can_send_marketing_email(p_email text)
RETURNS boolean
LANGUAGE sql STABLE
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
  SELECT EXISTS (
    SELECT 1
      FROM public.company_contacts c
     WHERE c.corporate_email = public.pt_normalize_email(p_email)
       AND c.marketing_status = 'active'
       AND NOT EXISTS (
         SELECT 1 FROM optout.excluded_contacts e
          WHERE e.email = c.corporate_email
             OR (c.nit IS NOT NULL AND e.nit = c.nit)
       )
  )
$$;

-- 4) Vista lista para el futuro módulo de envío: solo contactos a los que SÍ se
--    puede escribir (activos, con correo y fuera de la lista de exclusión).
CREATE OR REPLACE VIEW public.v_marketing_sendable_contacts AS
SELECT c.id,
       c.company_name,
       c.nit,
       c.nit_dv,
       c.corporate_email,
       c.contact_name,
       c.role_title,
       c.industry,
       c.city,
       c.country,
       c.lead_source,
       c.tags
  FROM public.company_contacts c
 WHERE c.marketing_status = 'active'
   AND c.corporate_email IS NOT NULL
   AND NOT EXISTS (
     SELECT 1 FROM optout.excluded_contacts e
      WHERE e.email = c.corporate_email
         OR (e.nit IS NOT NULL AND e.nit = c.nit)
   );

COMMENT ON VIEW public.v_marketing_sendable_contacts IS 'Destinatarios permitidos para campañas. El módulo de envío debe leer SOLO de aquí.';
