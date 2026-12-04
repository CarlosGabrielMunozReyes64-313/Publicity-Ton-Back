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
  CONSTRAINT ck_company_contacts_channel  CHECK (corporate_email IS NOT NULL OR phone_number IS NOT NULL)
);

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

COMMENT ON TABLE  optout.excluded_contacts IS 'Correos (y opcionalmente NIT) que no deben recibir publicidad. Se consulta antes de cualquier envío.';
COMMENT ON COLUMN optout.excluded_contacts.source IS 'manual · import · future_email_unsubscribe (enlace de baja de un correo) · webhook (n8n, proveedor de correo)';

-- uq_excluded_contacts_email ya crea el índice único del correo.
CREATE INDEX IF NOT EXISTS ix_excluded_contacts_nit
  ON optout.excluded_contacts (nit)
  WHERE nit IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_excluded_contacts_declined_at
  ON optout.excluded_contacts (declined_at DESC);
CREATE INDEX IF NOT EXISTS ix_excluded_contacts_source
  ON optout.excluded_contacts (source);

CREATE OR REPLACE FUNCTION optout.excluded_contacts_before_write()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
  NEW.email := public.pt_normalize_email(NEW.email);
  NEW.nit   := public.pt_nit_base(NEW.nit);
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
       c.country
  FROM public.company_contacts c
 WHERE c.marketing_status = 'active'
   AND c.corporate_email IS NOT NULL
   AND NOT EXISTS (
     SELECT 1 FROM optout.excluded_contacts e
      WHERE e.email = c.corporate_email
         OR (e.nit IS NOT NULL AND e.nit = c.nit)
   );

COMMENT ON VIEW public.v_marketing_sendable_contacts IS 'Destinatarios permitidos para campañas. El módulo de envío debe leer SOLO de aquí.';
