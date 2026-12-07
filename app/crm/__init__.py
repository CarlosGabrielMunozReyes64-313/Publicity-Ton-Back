"""Módulo CRM integrado en Publicity-Ton-Back.

Antes era un microservicio aparte (Node.js + Express + Prisma, repositorio Publicity-Ton-CRM).
Ahora vive dentro del backend, comparte la misma base de datos y las mismas sesiones:

    app/crm/
    ├── context.py      Datos de la petición (IP, User-Agent, X-Request-ID) para la auditoría
    ├── audit.py        Bitácora `audit_events` (solo inserción) + logs en la terminal ("audit")
    ├── suppression.py  Índice de exclusión: correo, teléfono y dominio de empresa (baja por NIT)
    ├── flags.py        Marca/desmarca en `contacts` los datos recolectados que están excluidos
    ├── guard.py        Filtro que usan el webhook de ingesta y el motor de scraping
    ├── marketing.py    getMarketingEligibility / canSendMarketingEmail / filterSendableEmails
    ├── signatures.py   Firma HMAC del webhook de bajas (X-Signature: t=…,v1=…)
    ├── compat.py       Formato de respuesta del antiguo CRM (camelCase, roles en mayúsculas)
    ├── errors.py       Errores {"error": {...}} en las rutas del CRM (además de "detail")
    └── routers/        /api/crm/* y alias de las rutas originales (/api/suppressions, /api/admin/users)

Tablas (una sola base; ver sql/postgres_schema.sql):
    app_users             (compartida)        ← app_users del CRM
    company_contacts      (+ lead_source, tags) ← company_contacts del CRM
    optout.excluded_contacts (+ decline_reason, phone, ip_address, user_agent, contact_id)
                                              ← unsubscribed_contacts del CRM
    audit_events          (nueva)

Uso desde otros módulos (p. ej. un futuro motor de envíos):

    from app.crm.marketing import can_send_marketing_email
    if not can_send_marketing_email("gerencia@empresa.co"):
        return
"""

CRM_PREFIX = "/api/crm"
# Rutas originales del microservicio que se conservan como alias (mismo comportamiento)
CRM_LEGACY_PREFIXES = ("/api/suppressions", "/api/admin/users")
