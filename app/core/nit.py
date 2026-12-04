"""NIT colombiano: limpieza, dígito de verificación (DIAN) y formato.

Reglas (idénticas a las funciones `public.pt_*` de sql/postgres_schema.sql):
- Se eliminan espacios, puntos, comas y guiones bajos: '900.123.456-7' → '900123456-7'.
- Con guion antes de un único dígito final, ese dígito es el DV: base '900123456', DV 7.
- Sin guion, todo el número es la base y el DV se calcula.
- Se guarda la BASE (clave única) y el DV aparte. Para países distintos de CO se guarda la
  identificación tributaria tal cual (letras, números y guiones), sin validar el DV.
"""

from __future__ import annotations

import re

_WEIGHTS = (3, 7, 13, 17, 19, 23, 29, 37, 41, 43, 47, 53, 59, 67, 71)
_CLEAN_RE = re.compile(r"[\s.,_]")
_WITH_DV_RE = re.compile(r"^([0-9]+)-([0-9])$")
_VALID_RE = re.compile(r"^[0-9A-Z-]{3,20}$")
_CO_BASE_RE = re.compile(r"^[0-9]{3,15}$")


class NitError(ValueError):
    """NIT con formato o dígito de verificación inválido."""


def clean_nit(raw: object) -> str | None:
    if raw is None:
        return None
    value = _CLEAN_RE.sub("", str(raw)).upper()
    return value or None


def nit_check_digit(base: str) -> int:
    """Dígito de verificación DIAN (módulo 11). nit_check_digit('800197268') == 4"""
    if not re.fullmatch(r"[0-9]{1,15}", base):
        raise NitError("El NIT debe tener solo números (máximo 15) para calcular el DV")
    total = sum(int(digit) * weight for digit, weight in zip(reversed(base), _WEIGHTS, strict=False))
    remainder = total % 11
    return remainder if remainder < 2 else 11 - remainder


def nit_base(raw: object) -> str | None:
    """Forma canónica para cruzar con la lista de exclusión: base sin DV."""
    value = clean_nit(raw)
    if value is None:
        return None
    match = _WITH_DV_RE.match(value)
    return match.group(1) if match else value


def normalize_nit(raw: object, country: str = "CO") -> tuple[str | None, int | None]:
    """Devuelve (base, dv). Lanza NitError si el formato o el DV no son válidos."""
    value = clean_nit(raw)
    if value is None:
        return None, None
    given_dv: int | None = None
    match = _WITH_DV_RE.match(value)
    if match:
        value, given_dv = match.group(1), int(match.group(2))
    if not _VALID_RE.match(value):
        raise NitError("NIT inválido: usa solo números (y letras o guiones si es extranjero), de 3 a 20 caracteres")
    if (country or "CO").upper() == "CO":
        if not _CO_BASE_RE.match(value):
            raise NitError("NIT colombiano inválido: escribe solo números, con o sin el DV (ej. 900123456-7)")
        expected = nit_check_digit(value)
        if given_dv is not None and given_dv != expected:
            raise NitError(f"El dígito de verificación del NIT {value} debería ser {expected}, no {given_dv}")
        return value, expected
    return value, given_dv


def format_nit(base: str | None, dv: int | None) -> str | None:
    if not base:
        return None
    return f"{base}-{dv}" if dv is not None else base
