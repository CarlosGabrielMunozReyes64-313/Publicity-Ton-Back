"""Formato de datos del antiguo microservicio CRM (Prisma → JSON camelCase).

El backend guarda roles y estados en minúsculas (`admin`, `active`) y los orígenes de baja con sus
propios nombres; las rutas del CRM responden como lo hacía el microservicio:

    roles:            ADMIN · OPERATOR · VIEWER
    marketing_status: ACTIVE · UNSUBSCRIBED · BOUNCED
    decline_source:   MANUAL_ADMIN · EXTERNAL_IMPORT · FUTURE_EMAIL_LINK · API_WEBHOOK
"""

from __future__ import annotations

from typing import Any

from app.constants import MarketingStatus, OptoutSource, UserRole
from app.core.nit import NitError, format_nit, nit_check_digit

CRM_SOURCE_BY_OPTOUT: dict[OptoutSource, str] = {
    OptoutSource.MANUAL: "MANUAL_ADMIN",
    OptoutSource.IMPORT: "EXTERNAL_IMPORT",
    OptoutSource.FUTURE_EMAIL_UNSUBSCRIBE: "FUTURE_EMAIL_LINK",
    OptoutSource.WEBHOOK: "API_WEBHOOK",
}
OPTOUT_BY_CRM_SOURCE: dict[str, OptoutSource] = {value: key for key, value in CRM_SOURCE_BY_OPTOUT.items()}
CRM_SOURCES: tuple[str, ...] = tuple(CRM_SOURCE_BY_OPTOUT.values())


def crm_role(role: UserRole | str) -> str:
    return (role.value if isinstance(role, UserRole) else str(role)).upper()


def parse_role(value: str | UserRole | None) -> UserRole | None:
    if value is None or value == "":
        return None
    if isinstance(value, UserRole):
        return value
    try:
        return UserRole(str(value).strip().lower())
    except ValueError as exc:
        raise ValueError("role inválido: usa ADMIN, OPERATOR o VIEWER") from exc


def crm_status(status: MarketingStatus | str | None) -> str | None:
    if status is None:
        return None
    return (status.value if isinstance(status, MarketingStatus) else str(status)).upper()


def crm_source(source: OptoutSource | str) -> str:
    value = source if isinstance(source, OptoutSource) else OptoutSource(source)
    return CRM_SOURCE_BY_OPTOUT[value]


def optout_source(value: str) -> OptoutSource:
    key = value.strip().upper()
    if key in OPTOUT_BY_CRM_SOURCE:
        return OPTOUT_BY_CRM_SOURCE[key]
    return OptoutSource(value.strip().lower())


def crm_nit(base: str | None) -> str | None:
    """El CRM mostraba el NIT con DV (900123456-8); el backend guarda la base."""
    if not base:
        return None
    if base.isdigit() and len(base) <= 15:
        try:
            return format_nit(base, nit_check_digit(base))
        except NitError:  # pragma: no cover - ya validado
            return base
    return base


def _iso(value: Any) -> Any:
    return value.isoformat().replace("+00:00", "Z") if hasattr(value, "isoformat") else value


def crm_user(user: Any, approver: Any | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": str(user.id),
        "fullName": user.full_name,
        "email": user.email,
        "role": crm_role(user.role),
        "isApproved": bool(user.is_approved),
        "approvedById": str(user.approved_by) if user.approved_by else None,
        "approvedAt": _iso(user.approved_at),
        "isActive": bool(user.is_active),
        "lastLoginAt": _iso(user.last_login_at),
        "createdAt": _iso(user.created_at),
        "updatedAt": _iso(user.updated_at),
        "status": user.status,
    }
    if approver is not None:
        data["approvedBy"] = {"id": str(approver.id), "fullName": approver.full_name, "email": approver.email}
    return data


def crm_suppression(row: Any) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "email": row.email,
        "nit": crm_nit(row.nit),
        "phone": row.phone,
        "contactId": str(row.contact_id) if row.contact_id else None,
        "declineReason": row.decline_reason,
        "declineSource": crm_source(row.source),
        "campaignReference": row.campaign_ref,
        "declinedAt": _iso(row.declined_at),
        "ipAddress": row.ip_address,
        "userAgent": row.user_agent,
        "reason": row.reason,
        "notes": row.notes,
        "registeredBy": str(row.registered_by) if row.registered_by else None,
    }


def crm_eligibility(result: Any) -> dict[str, Any]:
    data: dict[str, Any] = {"allowed": result.allowed, "reason": result.reason, "email": result.email}
    if result.contact_id is not None:
        data["contactId"] = str(result.contact_id)
    if result.marketing_status is not None:
        data["marketingStatus"] = crm_status(result.marketing_status)
    if result.suppressed_at is not None:
        data["suppressedAt"] = _iso(result.suppressed_at)
    if getattr(result, "matched_domain", None):
        data["matchedDomain"] = result.matched_domain
    return data
