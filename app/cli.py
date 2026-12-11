"""Comandos de mantenimiento.

    python -m app.cli db-init                       # crea/actualiza ambos bloques (idempotente)
    python -m app.cli db-status                     # muestra la configuración y las tablas
    python -m app.cli create-admin --email a@b.co --name "Ana Admin"
    python -m app.cli check-optout ventas@empresa.co
    python -m app.cli classify-contacts [--all]     # clasifica por país y sector los contactos sin clasificar

Módulo CRM integrado:
    python -m app.cli crm-import --from-url postgresql://u:p@host/publicity_crm [--dry-run]
    python -m app.cli optout-resync                 # re-aplica la lista a contactos empresariales y recolectados
    python -m app.cli audit-prune [--days 1825]     # borra eventos de auditoría más antiguos (modo mantenimiento)
    python -m app.cli unsubscribe-url correo@cliente.co [--campaign CAMP-2026-12]
    python -m app.cli sign-webhook '{"email":"baja@cliente.co"}'   # cabecera X-Signature de prueba

En Railway:
- Pre-Deploy Command:  python -m app.cli db-init
- Primer admin:        railway ssh  →  python -m app.cli create-admin ...
  (o desde tu equipo:  DATABASE_URL="<DATABASE_PUBLIC_URL>" python -m app.cli create-admin ...)
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys

from sqlalchemy import inspect


def _db_init(_args: argparse.Namespace) -> int:
    from app.database import apply_postgres_schema, describe_layout, init_db

    layout = describe_layout()
    print(f"Base principal : {layout['main']}")
    print(f"Lista exclusión: {layout['optout']} (modo {layout['optout_mode']})")
    applied = apply_postgres_schema()
    for line in applied:
        print(f"  ✓ {line}")
    init_db(apply_schema=False)
    print("Listo: estructuras creadas/actualizadas.")
    if not getattr(_args, "skip_resync", False):
        # Módulo CRM: los contactos recolectados antes de una baja quedan marcados como excluidos
        from app.crm.flags import resync_flags
        from app.crm.suppression import full_index
        from app.database import SessionLocal, optout_session

        with SessionLocal() as db, optout_session() as odb:
            flagged, cleared = resync_flags(db, full_index(odb, db))
        print(f"Lista de exclusión aplicada a contactos recolectados: {flagged} marcados, {cleared} desmarcados.")
    return 0


def _db_status(_args: argparse.Namespace) -> int:
    from app.database import OPTOUT_SCHEMA, describe_layout, engine, optout_engine

    layout = describe_layout()
    for key, value in layout.items():
        print(f"{key:12}: {value}")
    main_tables = sorted(inspect(engine).get_table_names())
    schema = OPTOUT_SCHEMA if optout_engine.dialect.name == "postgresql" else None
    optout_tables = sorted(inspect(optout_engine).get_table_names(schema=schema))
    print(f"tablas (principal): {', '.join(main_tables) or '—'}")
    print(f"tablas (optout)   : {', '.join(optout_tables) or '—'}")
    return 0


def _create_admin(args: argparse.Namespace) -> int:
    from app.core.accounts import create_admin
    from app.core.normalizer import normalize_email
    from app.crm.audit import Actor
    from app.core.passwords import password_problems
    from app.database import SessionLocal, init_db

    email = normalize_email(args.email)
    if email is None:
        print("Correo inválido", file=sys.stderr)
        return 2
    password = os.getenv(args.password_env) if args.password_env else None
    if not password:
        if not sys.stdin.isatty():
            print("Indica la contraseña con --password-env VARIABLE (no hay terminal interactiva)", file=sys.stderr)
            return 2
        password = getpass.getpass("Contraseña del admin: ")
        if password != getpass.getpass("Repite la contraseña: "):
            print("Las contraseñas no coinciden", file=sys.stderr)
            return 2
    problems = password_problems(password, email=email)
    if problems:
        print("Contraseña débil: " + "; ".join(problems), file=sys.stderr)
        return 2
    init_db()
    with SessionLocal() as db:
        user = create_admin(db, email=email, full_name=args.name.strip(), password=password, audit_actor=Actor.cli())
    print(f"Admin listo: {user.email} (aprobado y activo). Ya puede iniciar sesión en POST /api/auth/login")
    return 0


def _check_optout(args: argparse.Namespace) -> int:
    from app.core.optout import is_email_excluded

    excluded = is_email_excluded(args.email)
    print(f"{args.email}: {'EXCLUIDO (no enviar publicidad)' if excluded else 'no está en la lista'}")
    return 1 if excluded else 0


def _classify_contacts(args: argparse.Namespace) -> int:
    from app.core.backfill import classify_existing
    from app.database import init_db

    init_db(apply_schema=False)

    def progress(done: int, total: int) -> None:
        print(f"\r  {done} de {total} contactos", end="", flush=True)

    done = classify_existing(reclassify_all=args.all, progress=progress)
    print(f"\nListo: {done} contactos clasificados por país y sector.")
    return 0


def _crm_import(args: argparse.Namespace) -> int:
    from app.crm.migrate import import_from_crm
    from app.database import init_db

    init_db()
    try:
        report = import_from_crm(args.from_url, dry_run=args.dry_run)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(f"Origen: {report.source}{'  (simulación, no se guardó nada)' if report.dry_run else ''}")
    for name in ("users", "company_contacts", "suppressions"):
        table = getattr(report, name)
        print(f"  {name:17}: {table.read} leídos · {table.imported} importados · {table.skipped} omitidos")
        for problem in table.problems:
            print(f"      ! {problem}")
    return 0


def _optout_resync(_args: argparse.Namespace) -> int:
    from app.core.optout import resync_marketing_status
    from app.crm.flags import resync_flags
    from app.crm.suppression import full_index, invalidate_cache
    from app.database import SessionLocal, init_db, optout_session

    init_db()
    with SessionLocal() as db, optout_session() as odb:
        marked = resync_marketing_status(db, odb)
        invalidate_cache()
        flagged, cleared = resync_flags(db, full_index(odb, db))
    print(f"Contactos empresariales marcados: {marked}")
    print(f"Contactos recolectados: {flagged} marcados, {cleared} desmarcados")
    return 0


def _audit_prune(args: argparse.Namespace) -> int:
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import delete, func, select

    from app.config import settings
    from app.core.accounts import enable_maintenance
    from app.database import SessionLocal
    from app.models import AuditEvent

    days = max(30, args.days or settings.audit_retention_days)
    limit = datetime.now(timezone.utc) - timedelta(days=days)
    with SessionLocal() as db:
        count = db.scalar(select(func.count(AuditEvent.id)).where(AuditEvent.occurred_at < limit)) or 0
        if args.dry_run or not count:
            print(f"Eventos anteriores a {limit:%Y-%m-%d}: {count}{' (simulación)' if args.dry_run else ''}")
            return 0
        enable_maintenance(db)
        db.execute(delete(AuditEvent).where(AuditEvent.occurred_at < limit))
        db.commit()
    print(f"Eliminados {count} eventos de auditoría anteriores a {limit:%Y-%m-%d}")
    return 0


def _unsubscribe_url(args: argparse.Namespace) -> int:
    from urllib.parse import quote

    from app.config import settings
    from app.core.normalizer import normalize_email
    from app.core.tokens import create_unsubscribe_token

    email = normalize_email(args.email)
    if email is None:
        print("Correo inválido", file=sys.stderr)
        return 2
    base = settings.public_base_url or "http://127.0.0.1:8000"
    token = create_unsubscribe_token(email, args.campaign)
    print(f"{base}/api/crm/suppressions/decline?token={quote(token)}")
    if not settings.optout_public_unsubscribe_enabled:
        print("Aviso: OPTOUT_PUBLIC_UNSUBSCRIBE_ENABLED=false, el enlace responderá 404", file=sys.stderr)
    return 0


def _sign_webhook(args: argparse.Namespace) -> int:
    from app.config import settings
    from app.crm.signatures import sign_webhook_body

    secret = settings.suppression_webhook_secret
    if not secret:
        print("Define SUPPRESSION_WEBHOOK_SECRET", file=sys.stderr)
        return 2
    print(f"X-Signature: {sign_webhook_body(args.body, secret)}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli", description="Mantenimiento de Publicity-Ton")
    sub = parser.add_subparsers(dest="command", required=True)

    db_init = sub.add_parser("db-init", help="Crea/actualiza las tablas de ambos bloques")
    db_init.add_argument("--skip-resync", action="store_true", help="No re-aplicar la lista a los contactos recolectados")
    db_init.set_defaults(func=_db_init)
    sub.add_parser("db-status", help="Muestra la configuración y las tablas").set_defaults(func=_db_status)

    admin = sub.add_parser("create-admin", help="Crea o promueve un administrador aprobado")
    admin.add_argument("--email", required=True)
    admin.add_argument("--name", required=True)
    admin.add_argument("--password-env", help="Variable de entorno con la contraseña (útil sin terminal)")
    admin.set_defaults(func=_create_admin)

    check = sub.add_parser("check-optout", help="¿Este correo está en la lista de exclusión?")
    check.add_argument("email")
    check.set_defaults(func=_check_optout)

    classify = sub.add_parser("classify-contacts", help="Clasifica los contactos por país y sector")
    classify.add_argument("--all", action="store_true", help="Volver a clasificar también los ya clasificados")
    classify.set_defaults(func=_classify_contacts)

    crm_import = sub.add_parser("crm-import", help="Importa usuarios, contactos y bajas de una base del antiguo CRM")
    crm_import.add_argument("--from-url", required=True, help="URL PostgreSQL de la base del CRM (Node/Prisma)")
    crm_import.add_argument("--dry-run", action="store_true", help="Solo cuenta lo que se importaría")
    crm_import.set_defaults(func=_crm_import)

    sub.add_parser(
        "optout-resync", help="Re-aplica la lista de exclusión a contactos empresariales y recolectados"
    ).set_defaults(func=_optout_resync)

    prune = sub.add_parser("audit-prune", help="Borra eventos de auditoría más antiguos que N días")
    prune.add_argument("--days", type=int, default=None, help="Por defecto AUDIT_RETENTION_DAYS (1825)")
    prune.add_argument("--dry-run", action="store_true")
    prune.set_defaults(func=_audit_prune)

    link = sub.add_parser("unsubscribe-url", help="Genera el enlace firmado de baja de un destinatario")
    link.add_argument("email")
    link.add_argument("--campaign", default=None)
    link.set_defaults(func=_unsubscribe_url)

    sign = sub.add_parser("sign-webhook", help="Calcula la cabecera X-Signature de un cuerpo JSON (pruebas)")
    sign.add_argument("body", help="Cuerpo exacto que se enviará")
    sign.set_defaults(func=_sign_webhook)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
