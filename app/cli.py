"""Comandos de mantenimiento.

    python -m app.cli db-init                       # crea/actualiza ambos bloques (idempotente)
    python -m app.cli db-status                     # muestra la configuración y las tablas
    python -m app.cli create-admin --email a@b.co --name "Ana Admin"
    python -m app.cli check-optout ventas@empresa.co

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
        user = create_admin(db, email=email, full_name=args.name.strip(), password=password)
    print(f"Admin listo: {user.email} (aprobado y activo). Ya puede iniciar sesión en POST /api/auth/login")
    return 0


def _check_optout(args: argparse.Namespace) -> int:
    from app.core.optout import is_email_excluded

    excluded = is_email_excluded(args.email)
    print(f"{args.email}: {'EXCLUIDO (no enviar publicidad)' if excluded else 'no está en la lista'}")
    return 1 if excluded else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli", description="Mantenimiento de Publicity-Ton")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("db-init", help="Crea/actualiza las tablas de ambos bloques").set_defaults(func=_db_init)
    sub.add_parser("db-status", help="Muestra la configuración y las tablas").set_defaults(func=_db_status)

    admin = sub.add_parser("create-admin", help="Crea o promueve un administrador aprobado")
    admin.add_argument("--email", required=True)
    admin.add_argument("--name", required=True)
    admin.add_argument("--password-env", help="Variable de entorno con la contraseña (útil sin terminal)")
    admin.set_defaults(func=_create_admin)

    check = sub.add_parser("check-optout", help="¿Este correo está en la lista de exclusión?")
    check.add_argument("email")
    check.set_defaults(func=_check_optout)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
