-- Copia del esquema del antiguo microservicio Publicity-Ton-CRM (sql/001_schema.sql).
-- Solo para la prueba de `python -m app.cli crm-import` (tests/test_crm.py).
-- =============================================================================
-- Publicity-Ton CRM · Esquema PostgreSQL (>= 13)
--   1. app_users              Usuarios de la app (acceso por invitación / aprobación de ADMIN)
--   2. company_contacts       Contactos empresariales / leads
--   3. unsubscribed_contacts  Lista global de supresión (opt-out, Habeas Data / Ley 1581 de 2012)
--
-- El script es idempotente: puede ejecutarse varias veces sin duplicar objetos.
--   psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f sql/001_schema.sql
-- =============================================================================

SET client_min_messages = warning;

BEGIN;

-- -----------------------------------------------------------------------------
-- Extensiones
-- -----------------------------------------------------------------------------
CREATE EXTENSION IF NOT EXISTS pgcrypto;     -- gen_random_uuid(), digest()
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";  -- uuid_generate_v4() (compatibilidad con otras herramientas)
CREATE EXTENSION IF NOT EXISTS pg_trgm;      -- búsqueda aproximada por nombre de empresa

-- -----------------------------------------------------------------------------
-- Tipos ENUM
-- -----------------------------------------------------------------------------
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'user_role') THEN
    CREATE TYPE user_role AS ENUM ('ADMIN', 'OPERATOR', 'VIEWER');
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'marketing_status') THEN
    CREATE TYPE marketing_status AS ENUM ('ACTIVE', 'UNSUBSCRIBED', 'BOUNCED');
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'decline_source') THEN
    CREATE TYPE decline_source AS ENUM ('MANUAL_ADMIN', 'EXTERNAL_IMPORT', 'FUTURE_EMAIL_LINK', 'API_WEBHOOK');
  END IF;
END
$$;

-- -----------------------------------------------------------------------------
-- Funciones de normalización y validación (reutilizadas por triggers y CHECKs)
-- -----------------------------------------------------------------------------

-- Correo: minúsculas y sin espacios
CREATE OR REPLACE FUNCTION normalize_email(raw text)
RETURNS text LANGUAGE sql IMMUTABLE AS $$
  SELECT NULLIF(lower(btrim(raw)), '')
$$;

CREATE OR REPLACE FUNCTION is_valid_email(value text)
RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
  SELECT value IS NOT NULL
     AND length(value) <= 254
     AND value = lower(value)
     AND value ~ '^[a-z0-9.!#$%&''*+/=?^_`{|}~-]+@[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$'
$$;

-- Dígito de verificación del NIT (algoritmo módulo 11 de la DIAN)
CREATE OR REPLACE FUNCTION nit_check_digit(base text)
RETURNS integer LANGUAGE plpgsql IMMUTABLE STRICT AS $$
DECLARE
  weights constant integer[] := ARRAY[3, 7, 13, 17, 19, 23, 29, 37, 41, 43, 47, 53, 59, 67, 71];
  total integer := 0;
  n integer := length(base);
BEGIN
  IF base !~ '^[0-9]{1,15}$' THEN
    RETURN NULL;
  END IF;
  FOR i IN 1..n LOOP
    total := total + substr(base, n - i + 1, 1)::integer * weights[i];
  END LOOP;
  total := total % 11;
  RETURN CASE WHEN total IN (0, 1) THEN total ELSE 11 - total END;
END
$$;

-- NIT normalizado como "900123456-8". Acepta puntos, espacios y el DV con o sin guion.
CREATE OR REPLACE FUNCTION normalize_nit(raw text)
RETURNS text LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE
  v text;
  base text;
  dv text;
BEGIN
  IF raw IS NULL OR btrim(raw) = '' THEN
    RETURN NULL;
  END IF;
  v := regexp_replace(upper(raw), '[^0-9-]', '', 'g');
  IF v ~ '^[0-9]{5,15}-[0-9]$' THEN
    base := split_part(v, '-', 1);
    dv := split_part(v, '-', 2);
  ELSIF v ~ '^[0-9]{6,16}$' THEN
    base := left(v, length(v) - 1);
    dv := right(v, 1);
  ELSE
    RAISE EXCEPTION 'NIT con formato inválido: "%". Usa 900123456-8', raw
      USING ERRCODE = 'check_violation';
  END IF;
  IF nit_check_digit(base) <> dv::integer THEN
    RAISE EXCEPTION 'Dígito de verificación incorrecto para el NIT %: debería ser %', base, nit_check_digit(base)
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN base || '-' || dv;
END
$$;

CREATE OR REPLACE FUNCTION is_valid_nit(value text)
RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
  SELECT value ~ '^[0-9]{5,15}-[0-9]$'
     AND nit_check_digit(split_part(value, '-', 1)) = split_part(value, '-', 2)::integer
$$;

-- Teléfono en formato E.164 (+573001234567). Con país Colombia, 10 dígitos reciben +57.
CREATE OR REPLACE FUNCTION normalize_phone(raw text, default_country_code text DEFAULT NULL)
RETURNS text LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE
  v text;
  digits text;
BEGIN
  IF raw IS NULL OR btrim(raw) = '' THEN
    RETURN NULL;
  END IF;
  v := btrim(raw);
  digits := regexp_replace(v, '[^0-9]', '', 'g');
  IF left(v, 1) = '+' THEN
    RETURN '+' || digits;
  ELSIF left(digits, 2) = '00' THEN
    RETURN '+' || substr(digits, 3);
  ELSIF default_country_code IS NOT NULL AND length(digits) = 10 THEN
    RETURN '+' || default_country_code || digits;
  END IF;
  RETURN '+' || digits;
END
$$;

CREATE OR REPLACE FUNCTION is_valid_phone(value text)
RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
  SELECT value ~ '^\+[1-9][0-9]{6,14}$'
$$;

-- Indicativo por defecto según el país del contacto
CREATE OR REPLACE FUNCTION country_calling_code(country text)
RETURNS text LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE lower(btrim(coalesce(country, '')))
    WHEN 'colombia' THEN '57'
    WHEN 'co' THEN '57'
    ELSE NULL
  END
$$;

-- updated_at automático
CREATE OR REPLACE FUNCTION set_updated_at()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  NEW.updated_at := now();
  RETURN NEW;
END
$$;

-- =============================================================================
-- 1. app_users
-- =============================================================================
CREATE TABLE IF NOT EXISTS app_users (
  id             uuid         PRIMARY KEY DEFAULT gen_random_uuid(),
  full_name      varchar(150) NOT NULL,
  email          varchar(254) NOT NULL,
  password_hash  text         NOT NULL,
  role           user_role    NOT NULL DEFAULT 'OPERATOR',
  is_approved    boolean      NOT NULL DEFAULT false,
  approved_by    uuid         NULL REFERENCES app_users (id) ON DELETE SET NULL,
  approved_at    timestamptz  NULL,
  is_active      boolean      NOT NULL DEFAULT true,
  last_login_at  timestamptz  NULL,
  created_at     timestamptz  NOT NULL DEFAULT now(),
  updated_at     timestamptz  NOT NULL DEFAULT now(),

  CONSTRAINT app_users_email_key            UNIQUE (email),
  CONSTRAINT app_users_email_format_chk     CHECK (is_valid_email(email)),
  CONSTRAINT app_users_full_name_chk        CHECK (length(btrim(full_name)) > 0),
  CONSTRAINT app_users_password_hash_chk    CHECK (length(password_hash) >= 20),
  CONSTRAINT app_users_approval_chk         CHECK (NOT is_approved OR approved_at IS NOT NULL),
  CONSTRAINT app_users_no_self_approval_chk CHECK (approved_by IS NULL OR approved_by <> id)
);

COMMENT ON TABLE  app_users IS 'Usuarios de la plataforma. Acceso cerrado: nadie entra sin is_approved = true otorgado por un ADMIN.';
COMMENT ON COLUMN app_users.is_approved IS 'Solo un ADMIN aprobado y activo puede ponerlo en true (trigger app_users_guard).';
COMMENT ON COLUMN app_users.approved_by IS 'ADMIN que otorgó el acceso (auditoría). NULL solo para el primer ADMIN (arranque).';
COMMENT ON COLUMN app_users.is_active IS 'false revoca el acceso sin borrar el historial.';

CREATE INDEX IF NOT EXISTS app_users_approved_by_idx ON app_users (approved_by);
CREATE INDEX IF NOT EXISTS app_users_pending_idx     ON app_users (created_at) WHERE is_approved = false;
CREATE INDEX IF NOT EXISTS app_users_active_role_idx ON app_users (role) WHERE is_active AND is_approved;

-- Normalización + reglas de aprobación + protección del último ADMIN
CREATE OR REPLACE FUNCTION app_users_guard()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  approver app_users%ROWTYPE;
  was_effective_admin boolean;
  is_effective_admin boolean;
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF OLD.role = 'ADMIN' AND OLD.is_approved AND OLD.is_active THEN
      PERFORM pg_advisory_xact_lock(hashtext('app_users_admins'));
      IF NOT EXISTS (
        SELECT 1 FROM app_users
        WHERE id <> OLD.id AND role = 'ADMIN' AND is_approved AND is_active
      ) THEN
        RAISE EXCEPTION 'No se puede eliminar al último ADMIN activo'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END IF;
    RETURN OLD;
  END IF;

  NEW.email := normalize_email(NEW.email);
  NEW.full_name := btrim(regexp_replace(NEW.full_name, '\s+', ' ', 'g'));

  -- Aprobación: false -> true (o alta ya aprobada)
  IF NEW.is_approved AND (TG_OP = 'INSERT' OR NOT OLD.is_approved) THEN
    IF NEW.approved_by IS NULL THEN
      -- Arranque: solo se permite sin aprobador si aún no existe ningún ADMIN efectivo
      PERFORM pg_advisory_xact_lock(hashtext('app_users_admins'));
      IF NEW.role <> 'ADMIN' OR EXISTS (
        SELECT 1 FROM app_users
        WHERE role = 'ADMIN' AND is_approved AND is_active AND id <> NEW.id
      ) THEN
        RAISE EXCEPTION 'approved_by es obligatorio: solo un ADMIN aprobado y activo puede aprobar usuarios'
          USING ERRCODE = 'insufficient_privilege';
      END IF;
    ELSE
      SELECT * INTO approver FROM app_users WHERE id = NEW.approved_by;
      IF NOT FOUND OR approver.role <> 'ADMIN' OR NOT approver.is_approved OR NOT approver.is_active THEN
        RAISE EXCEPTION 'Solo un ADMIN aprobado y activo puede aprobar usuarios'
          USING ERRCODE = 'insufficient_privilege';
      END IF;
    END IF;
    NEW.approved_at := coalesce(NEW.approved_at, now());
  ELSIF NOT NEW.is_approved THEN
    -- Retirar la aprobación limpia los datos de aprobación (para revocar conservando historial usa is_active = false)
    NEW.approved_by := NULL;
    NEW.approved_at := NULL;
  ELSIF TG_OP = 'UPDATE' AND (NEW.approved_by IS DISTINCT FROM OLD.approved_by OR NEW.approved_at IS DISTINCT FROM OLD.approved_at) THEN
    -- Los datos de auditoría de una aprobación existente no se reescriben
    NEW.approved_by := OLD.approved_by;
    NEW.approved_at := OLD.approved_at;
  END IF;

  -- No dejar el sistema sin ningún ADMIN efectivo
  IF TG_OP = 'UPDATE' THEN
    was_effective_admin := OLD.role = 'ADMIN' AND OLD.is_approved AND OLD.is_active;
    is_effective_admin := NEW.role = 'ADMIN' AND NEW.is_approved AND NEW.is_active;
    IF was_effective_admin AND NOT is_effective_admin THEN
      PERFORM pg_advisory_xact_lock(hashtext('app_users_admins'));
      IF NOT EXISTS (
        SELECT 1 FROM app_users
        WHERE id <> OLD.id AND role = 'ADMIN' AND is_approved AND is_active
      ) THEN
        RAISE EXCEPTION 'Operación rechazada: % es el último ADMIN activo', OLD.email
          USING ERRCODE = 'restrict_violation';
      END IF;
    END IF;
  END IF;

  RETURN NEW;
END
$$;

DROP TRIGGER IF EXISTS app_users_guard_trg ON app_users;
CREATE TRIGGER app_users_guard_trg
  BEFORE INSERT OR UPDATE OR DELETE ON app_users
  FOR EACH ROW EXECUTE FUNCTION app_users_guard();

DROP TRIGGER IF EXISTS app_users_updated_at_trg ON app_users;
CREATE TRIGGER app_users_updated_at_trg
  BEFORE UPDATE ON app_users
  FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- =============================================================================
-- 2. company_contacts
-- =============================================================================
CREATE TABLE IF NOT EXISTS company_contacts (
  id                   uuid             PRIMARY KEY DEFAULT gen_random_uuid(),
  company_name         varchar(200)     NOT NULL,
  nit                  varchar(20)      NULL,
  corporate_email      varchar(254)     NOT NULL,
  phone_number         varchar(20)      NULL,
  secondary_phone      varchar(20)      NULL,
  contact_person_name  varchar(150)     NULL,
  contact_person_role  varchar(120)     NULL,
  industry_sector      varchar(120)     NULL,
  city                 varchar(100)     NULL,
  country              varchar(100)     NOT NULL DEFAULT 'Colombia',
  website_url          varchar(500)     NULL,
  lead_source          varchar(30)      NOT NULL DEFAULT 'MANUAL',
  tags                 text[]           NOT NULL DEFAULT '{}',
  notes                text             NULL,
  marketing_status     marketing_status NOT NULL DEFAULT 'ACTIVE',
  created_by           uuid             NOT NULL REFERENCES app_users (id) ON DELETE RESTRICT,
  created_at           timestamptz      NOT NULL DEFAULT now(),
  updated_at           timestamptz      NOT NULL DEFAULT now(),

  CONSTRAINT company_contacts_corporate_email_key UNIQUE (corporate_email),
  CONSTRAINT company_contacts_nit_key             UNIQUE (nit),
  CONSTRAINT company_contacts_name_chk            CHECK (length(btrim(company_name)) > 0),
  CONSTRAINT company_contacts_email_chk           CHECK (is_valid_email(corporate_email)),
  CONSTRAINT company_contacts_nit_chk             CHECK (nit IS NULL OR is_valid_nit(nit)),
  CONSTRAINT company_contacts_phone_chk           CHECK (phone_number IS NULL OR is_valid_phone(phone_number)),
  CONSTRAINT company_contacts_secondary_phone_chk CHECK (secondary_phone IS NULL OR is_valid_phone(secondary_phone)),
  CONSTRAINT company_contacts_website_chk         CHECK (website_url IS NULL OR website_url ~* '^https?://[^\s/$.?#].[^\s]*$'),
  CONSTRAINT company_contacts_lead_source_chk     CHECK (lead_source IN
    ('MANUAL', 'WEB_FORM', 'CSV_IMPORT', 'SCRAPING', 'API', 'REFERRAL', 'EVENT', 'OTHER')),
  CONSTRAINT company_contacts_tags_chk            CHECK (cardinality(tags) <= 50)
);

COMMENT ON TABLE  company_contacts IS 'Empresas prospecto o clientes para campañas.';
COMMENT ON COLUMN company_contacts.nit IS 'NIT con dígito de verificación (900123456-8), validado con el algoritmo de la DIAN.';
COMMENT ON COLUMN company_contacts.lead_source IS 'MANUAL, WEB_FORM, CSV_IMPORT, SCRAPING, API, REFERRAL, EVENT u OTHER.';
COMMENT ON COLUMN company_contacts.marketing_status IS 'Pasa a UNSUBSCRIBED automáticamente si el correo o el NIT está en unsubscribed_contacts.';

CREATE INDEX IF NOT EXISTS company_contacts_marketing_status_idx ON company_contacts (marketing_status);
CREATE INDEX IF NOT EXISTS company_contacts_created_by_idx       ON company_contacts (created_by);
CREATE INDEX IF NOT EXISTS company_contacts_location_idx         ON company_contacts (country, city);
CREATE INDEX IF NOT EXISTS company_contacts_industry_idx         ON company_contacts (industry_sector);
CREATE INDEX IF NOT EXISTS company_contacts_created_at_idx       ON company_contacts (created_at DESC);
CREATE INDEX IF NOT EXISTS company_contacts_tags_gin_idx         ON company_contacts USING gin (tags);
CREATE INDEX IF NOT EXISTS company_contacts_name_trgm_idx        ON company_contacts USING gin (company_name gin_trgm_ops);

-- =============================================================================
-- 3. unsubscribed_contacts (lista de supresión)
-- =============================================================================
CREATE TABLE IF NOT EXISTS unsubscribed_contacts (
  id                  uuid           PRIMARY KEY DEFAULT gen_random_uuid(),
  email               varchar(254)   NOT NULL,
  nit                 varchar(20)    NULL,
  contact_id          uuid           NULL REFERENCES company_contacts (id) ON DELETE SET NULL,
  decline_reason      varchar(30)    NULL,
  decline_source      decline_source NOT NULL DEFAULT 'MANUAL_ADMIN',
  campaign_reference  varchar(150)   NULL,
  declined_at         timestamptz    NOT NULL DEFAULT now(),
  ip_address          varchar(45)    NULL,
  user_agent          varchar(512)   NULL,

  CONSTRAINT unsubscribed_contacts_email_key  UNIQUE (email),
  CONSTRAINT unsubscribed_contacts_email_chk  CHECK (is_valid_email(email)),
  CONSTRAINT unsubscribed_contacts_nit_chk    CHECK (nit IS NULL OR is_valid_nit(nit)),
  CONSTRAINT unsubscribed_contacts_reason_chk CHECK (decline_reason IS NULL OR decline_reason IN
    ('NO_INTERESA', 'CORREO_INCORRECTO', 'SPAM', 'OTRO'))
);

COMMENT ON TABLE  unsubscribed_contacts IS 'Lista global de supresión: correos (o NIT completos) que declinaron publicidad. Nunca se envía a ellos.';
COMMENT ON COLUMN unsubscribed_contacts.nit IS 'Si se informa, la baja aplica a todos los contactos de esa empresa.';
COMMENT ON COLUMN unsubscribed_contacts.contact_id IS 'Se conserva la baja aunque el contacto se elimine (ON DELETE SET NULL).';

CREATE INDEX IF NOT EXISTS unsubscribed_contacts_nit_idx         ON unsubscribed_contacts (nit) WHERE nit IS NOT NULL;
CREATE INDEX IF NOT EXISTS unsubscribed_contacts_contact_id_idx  ON unsubscribed_contacts (contact_id);
CREATE INDEX IF NOT EXISTS unsubscribed_contacts_declined_at_idx ON unsubscribed_contacts (declined_at DESC);
CREATE INDEX IF NOT EXISTS unsubscribed_contacts_source_idx      ON unsubscribed_contacts (decline_source);

-- -----------------------------------------------------------------------------
-- Triggers de company_contacts: normalización y respeto de la lista de supresión
-- -----------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION company_contacts_normalize()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
  suppressed boolean;
BEGIN
  NEW.company_name        := btrim(regexp_replace(NEW.company_name, '\s+', ' ', 'g'));
  NEW.corporate_email     := normalize_email(NEW.corporate_email);
  NEW.nit                 := normalize_nit(NEW.nit);
  NEW.country             := coalesce(NULLIF(btrim(NEW.country), ''), 'Colombia');
  NEW.city                := NULLIF(btrim(NEW.city), '');
  NEW.phone_number        := normalize_phone(NEW.phone_number, country_calling_code(NEW.country));
  NEW.secondary_phone     := normalize_phone(NEW.secondary_phone, country_calling_code(NEW.country));
  NEW.contact_person_name := NULLIF(btrim(NEW.contact_person_name), '');
  NEW.contact_person_role := NULLIF(btrim(NEW.contact_person_role), '');
  NEW.industry_sector     := NULLIF(btrim(NEW.industry_sector), '');
  NEW.lead_source         := upper(btrim(coalesce(NEW.lead_source, 'MANUAL')));
  NEW.website_url         := NULLIF(btrim(NEW.website_url), '');
  IF NEW.website_url IS NOT NULL AND NEW.website_url !~* '^https?://' THEN
    NEW.website_url := 'https://' || NEW.website_url;
  END IF;
  NEW.tags := coalesce(
    ARRAY(
      SELECT DISTINCT lower(btrim(t))
      FROM unnest(coalesce(NEW.tags, '{}'::text[])) AS t
      WHERE btrim(t) <> ''
      ORDER BY 1
    ),
    '{}'::text[]
  );

  -- Lista de supresión global: por correo o por NIT de la empresa
  SELECT EXISTS (
    SELECT 1 FROM unsubscribed_contacts u
    WHERE u.email = NEW.corporate_email
       OR (NEW.nit IS NOT NULL AND u.nit = NEW.nit)
  ) INTO suppressed;

  IF suppressed THEN
    IF TG_OP = 'UPDATE' AND OLD.marketing_status <> 'ACTIVE' AND NEW.marketing_status = 'ACTIVE' THEN
      RAISE EXCEPTION 'El contacto % está en la lista de supresión: no puede reactivarse para publicidad', NEW.corporate_email
        USING ERRCODE = 'check_violation';
    END IF;
    NEW.marketing_status := 'UNSUBSCRIBED';
  END IF;

  RETURN NEW;
END
$$;

DROP TRIGGER IF EXISTS company_contacts_normalize_trg ON company_contacts;
CREATE TRIGGER company_contacts_normalize_trg
  BEFORE INSERT OR UPDATE ON company_contacts
  FOR EACH ROW EXECUTE FUNCTION company_contacts_normalize();

DROP TRIGGER IF EXISTS company_contacts_updated_at_trg ON company_contacts;
CREATE TRIGGER company_contacts_updated_at_trg
  BEFORE UPDATE ON company_contacts
  FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- -----------------------------------------------------------------------------
-- Triggers de unsubscribed_contacts
-- -----------------------------------------------------------------------------

-- Normaliza y enlaza la baja con el contacto existente (si lo hay)
CREATE OR REPLACE FUNCTION unsubscribed_contacts_normalize()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  NEW.email              := normalize_email(NEW.email);
  NEW.nit                := normalize_nit(NEW.nit);
  NEW.campaign_reference := NULLIF(btrim(NEW.campaign_reference), '');
  NEW.decline_reason     := NULLIF(upper(btrim(NEW.decline_reason)), '');
  NEW.user_agent         := left(NEW.user_agent, 512);
  IF NEW.contact_id IS NULL THEN
    SELECT c.id INTO NEW.contact_id
    FROM company_contacts c
    WHERE c.corporate_email = NEW.email
    LIMIT 1;
  END IF;
  RETURN NEW;
END
$$;

DROP TRIGGER IF EXISTS unsubscribed_contacts_normalize_trg ON unsubscribed_contacts;
CREATE TRIGGER unsubscribed_contacts_normalize_trg
  BEFORE INSERT OR UPDATE ON unsubscribed_contacts
  FOR EACH ROW EXECUTE FUNCTION unsubscribed_contacts_normalize();

-- Al registrar una baja, marca como UNSUBSCRIBED el contacto con ese correo (y toda la empresa si hay NIT)
CREATE OR REPLACE FUNCTION unsubscribed_contacts_propagate()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  UPDATE company_contacts c
     SET marketing_status = 'UNSUBSCRIBED'
   WHERE c.marketing_status <> 'UNSUBSCRIBED'
     AND (
          c.corporate_email = NEW.email
       OR (NEW.nit IS NOT NULL AND c.nit = NEW.nit)
     );
  RETURN NULL;
END
$$;

DROP TRIGGER IF EXISTS unsubscribed_contacts_propagate_trg ON unsubscribed_contacts;
CREATE TRIGGER unsubscribed_contacts_propagate_trg
  AFTER INSERT OR UPDATE OF email, nit ON unsubscribed_contacts
  FOR EACH ROW EXECUTE FUNCTION unsubscribed_contacts_propagate();

-- =============================================================================
-- Consultas de apoyo para el futuro motor de envíos
-- =============================================================================

-- true solo si el contacto existe, está ACTIVE y ni su correo ni su NIT están suprimidos
CREATE OR REPLACE FUNCTION can_send_marketing_email(p_email text)
RETURNS boolean LANGUAGE sql STABLE AS $$
  SELECT EXISTS (
    SELECT 1
    FROM company_contacts c
    WHERE c.corporate_email = normalize_email(p_email)
      AND c.marketing_status = 'ACTIVE'
      AND NOT EXISTS (
        SELECT 1 FROM unsubscribed_contacts u
        WHERE u.email = c.corporate_email
           OR (c.nit IS NOT NULL AND u.nit = c.nit)
      )
  )
$$;

CREATE OR REPLACE VIEW marketing_eligible_contacts AS
SELECT c.*
FROM company_contacts c
WHERE c.marketing_status = 'ACTIVE'
  AND NOT EXISTS (
    SELECT 1 FROM unsubscribed_contacts u
    WHERE u.email = c.corporate_email
       OR (c.nit IS NOT NULL AND u.nit = c.nit)
  );

COMMENT ON VIEW marketing_eligible_contacts IS 'Contactos a los que se puede enviar publicidad (ACTIVE y fuera de la lista de supresión).';

COMMIT;

-- -----------------------------------------------------------------------------
-- (Opcional) Rol de aplicación con privilegios mínimos. Ejecutar como superusuario:
--
--   CREATE ROLE publicity_app LOGIN PASSWORD 'cambia-esta-clave';
--   GRANT USAGE ON SCHEMA public TO publicity_app;
--   GRANT SELECT, INSERT, UPDATE ON app_users, company_contacts, unsubscribed_contacts TO publicity_app;
--   GRANT DELETE ON company_contacts TO publicity_app;          -- las bajas y los usuarios no se borran
--   GRANT SELECT ON marketing_eligible_contacts TO publicity_app;
--   GRANT EXECUTE ON FUNCTION can_send_marketing_email(text) TO publicity_app;
-- -----------------------------------------------------------------------------
