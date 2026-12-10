# -*- coding: utf-8 -*-
"""
server/app/routes/licenses.py
-----------------------------
Public ``/license/*`` HTTP routes — the entire contract the desktop
client and any admin UI need to talk to the license server.

NOTE ON AUTH
------------
The client-driven endpoints (``/activate``, ``/validate``,
``/start-trial``, ``/deactivate``, ``/info`` …) are intentionally
**not** authenticated: the desktop client calls them directly from
customer machines.

The privileged write endpoints ``/license/generate``,
``/license/disable`` and ``/license/enable`` are admin-only
(``Depends(require_admin_api)``) — they were previously left open with a
"firewall in production" note, but in the combined single-domain
deployment there is no network boundary to firewall, so they are now
gated by the same admin session as ``/license/reset``. The admin UI
already drives these operations through the authenticated
``/admin/api/*`` and ``/admin/*`` routes, so no client flow is affected.
"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from ..auth import require_admin_api
from ..schemas import (
    ActivateRequest,
    DisableRequest,
    EnableRequest,
    GenerateRequest,
    LicenseInfoRequest,
    LicenseResponse,
    ResetRequest,
    TrialRequest,
    ValidateRequest,
)
from ..services import events_service as _evt
from ..services import license_service as svc


# Fields on a license row that contain personally-identifiable info.
# Stripped from public ``/license/info`` / ``/license/license-info``
# responses — callers without an admin session see only operational
# fields (status, expiry, plan) so the desktop client can still display
# "your license expires on X", without leaking other customers' details
# to anyone who guesses a serial.
_PII_FIELDS = (
    "customer_name",
    "customer_first_name",
    "customer_last_name",
    "customer_email",
    "customer_phone",
    "hardware_id",
    "machine_uuid",
    "hostname",
    "public_ip",
    "client_public_ip",
    "notes",
)


def _strip_pii(response: dict) -> dict:
    """Return a shallow copy of ``response`` without PII fields."""
    if not isinstance(response, dict):
        return response
    out = dict(response)
    for k in _PII_FIELDS:
        out.pop(k, None)
    return out


def _is_admin_request(request: Request) -> bool:
    """True if the caller has a valid admin session cookie."""
    try:
        require_admin_api(request)
        return True
    except Exception:
        return False


router = APIRouter()


def _convert(err: svc.LicenseError) -> HTTPException:
    return HTTPException(status_code=err.status, detail=str(err))


def _client_ip(request: Request) -> str:
    try:
        fwd = request.headers.get("x-forwarded-for")
        if fwd:
            # Real client = LAST XFF entry behind Railway's single proxy
            # (the first is client-supplied and spoofable).
            parts = [p.strip() for p in fwd.split(",") if p.strip()]
            if parts:
                return parts[-1]
        return request.client.host if request.client else ""
    except Exception:
        return ""


def _user_agent(request: Request) -> str:
    try:
        return (request.headers.get("user-agent") or "")[:512]
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Client-driven flow (used by the desktop app)
# ---------------------------------------------------------------------------

@router.post("/activate", response_model=LicenseResponse)
def activate(req: ActivateRequest, request: Request):
    try:
        return svc.activate(
            req.serial_key, req.machine_id,
            ip=_client_ip(request), user_agent=_user_agent(request),
            machine_uuid=(req.machine_uuid or "").strip(),
            hostname=(req.hostname or "").strip(),
            public_ip=(req.public_ip or "").strip(),
            app_version=(req.app_version or "").strip(),
        )
    except svc.LicenseError as err:
        raise _convert(err)


@router.post("/validate", response_model=LicenseResponse)
def validate(req: ValidateRequest, request: Request):
    try:
        return svc.validate(
            req.serial_key, req.machine_id,
            ip=_client_ip(request), user_agent=_user_agent(request),
            machine_uuid=(req.machine_uuid or "").strip(),
            hostname=(req.hostname or "").strip(),
            public_ip=(req.public_ip or "").strip(),
            app_version=(req.app_version or "").strip(),
        )
    except svc.LicenseError as err:
        raise _convert(err)


@router.post("/start-trial", response_model=LicenseResponse)
def start_trial(req: TrialRequest, request: Request):
    try:
        return svc.start_trial(
            req.machine_id,
            ip=_client_ip(request), user_agent=_user_agent(request),
            name=(req.name or ""), phone=(req.phone or ""),
        )
    except svc.LicenseError as err:
        raise _convert(err)


@router.post("/reset", response_model=LicenseResponse,
             dependencies=[Depends(require_admin_api)])
def reset(req: ResetRequest, request: Request):
    """Release a license's machine-binding. **Admin-only** — resetting a
    customer's binding is privileged (NEW-SRV-1).
    """
    try:
        return svc.reset(
            req.serial_key, ip=_client_ip(request),
            actor=req.actor or "",
        )
    except svc.LicenseError as err:
        raise _convert(err)


@router.post("/deactivate", response_model=LicenseResponse)
def deactivate(req: ResetRequest, request: Request):
    """Customer-facing release of the machine-binding.

    Lets the desktop client itself free its license so the same serial
    can be activated on a different machine — the user's
    "נקה מפתח" button calls this.  No admin auth required, because
    the user is operating on their OWN serial from a machine that
    presumably has the license already bound (the desktop client
    only exposes this when a license is loaded).

    The server-side machinery is shared with :func:`reset` — both
    routes ultimately call ``svc.reset`` to NULL out the binding
    columns and flip the row to ``status='unused'``.  We tag the
    actor as ``"customer"`` (instead of an admin email) so the
    audit log differentiates the two channels.

    Anti-hijack (NEW-SRV / M-3): because this route is unauthenticated,
    anyone who merely KNOWS a serial could otherwise release another
    customer's binding. We therefore require proof that the caller is on
    the machine the license is currently bound to: when the license has a
    ``hardware_id``, the request's ``machine_uuid`` must match it. The
    legitimate "נקה מפתח" button is pressed on the bound machine, so it
    always carries the matching HWID. A license with no HWID binding
    (legacy / already unbound) is released as before. The admin-only
    :func:`reset` route is unaffected and can always release a binding.
    """
    try:
        incoming_hwid = (req.machine_uuid or "").strip()
        bound_hwid = ""
        try:
            _info = svc.get_info(req.serial_key)
            bound_hwid = (_info.get("hardware_id") or "").strip()
        except svc.LicenseError:
            # Unknown serial — nothing to protect; let svc.reset below
            # produce the canonical "not found" response.
            bound_hwid = ""
        if bound_hwid and bound_hwid != incoming_hwid:
            _evt.log_event(
                req.serial_key, None, "deactivate_hwid_mismatch",
                message="deactivate refused — caller HWID != bound HWID",
                ip=_client_ip(request), actor="client",
            )
            raise HTTPException(
                status_code=403,
                detail=("ניתן לנקות את המפתח רק מהמחשב שאליו הוא משויך. "
                        "אם אין לך גישה למחשב הקודם — פנה לתמיכה."),
            )
        return svc.reset(
            req.serial_key, ip=_client_ip(request),
            actor=(req.actor or "customer"),
        )
    except svc.LicenseError as err:
        raise _convert(err)


@router.get("/info/{serial_key}", response_model=LicenseResponse)
def info(serial_key: str, request: Request):
    """Public read of a license — PII fields are stripped for anonymous
    callers (NEW-SRV-2). An authenticated admin request returns the full
    payload including customer contact details.
    """
    try:
        data = svc.get_info(serial_key)
    except svc.LicenseError as err:
        raise _convert(err)
    if _is_admin_request(request):
        return data
    return _strip_pii(data)


@router.get("/whoami")
def whoami(request: Request):
    """Report back the client's IP as observed by the server.

    Used by the desktop client's settings screen to show the same
    "public IP" the admin dashboard sees on the activations row —
    regardless of whether the client is talking to a local server
    (127.0.0.1) or a remote one (the real WAN IP).
    """
    # ``X-Forwarded-For`` honours front-end proxies / load balancers.
    fwd = (request.headers.get("x-forwarded-for") or "").strip()
    if fwd:
        # Behind Railway's single edge proxy the genuine client IP is the
        # LAST entry (the edge appends the real peer); earlier entries are
        # client-supplied and spoofable.
        parts = [p.strip() for p in fwd.split(",") if p.strip()]
        ip = parts[-1] if parts else ""
    else:
        ip = (request.client.host if request.client else "") or ""
    return {"ip": ip}


@router.get("/latest-version")
def latest_version():
    """Public: the latest published app version.

    The desktop client's Settings → "בדוק עדכונים" calls this and compares the
    returned version with its own ``APP_VERSION``.  Empty string means the
    admin hasn't published a version yet (client treats that as "up to date").
    """
    from .. import database as _db
    return {"latest_version": _db.get_config("latest_version", "")}


class SetVersionRequest(BaseModel):
    version: str = Field(..., min_length=1, max_length=40)


@router.post("/latest-version", dependencies=[Depends(require_admin_api)])
def set_latest_version(req: SetVersionRequest, request: Request):
    """Admin-only: publish the latest app version clients should update to."""
    from .. import database as _db
    ver = (req.version or "").strip()
    if not ver:
        raise HTTPException(status_code=400, detail="version required")
    _db.set_config("latest_version", ver)
    return {"success": True, "latest_version": ver}


@router.post("/license-info", response_model=LicenseResponse)
def license_info(req: LicenseInfoRequest, request: Request):
    """POST alternative to ``GET /license/info/{key}`` — same PII policy."""
    try:
        data = svc.get_info(req.serial_key)
    except svc.LicenseError as err:
        raise _convert(err)
    if _is_admin_request(request):
        return data
    return _strip_pii(data)


# ---------------------------------------------------------------------------
# Client telemetry — write-only, used by the desktop client to announce
# offline-detected states so the admin dashboard stays accurate even when
# the app cannot reach the server to run a real ``/validate``.
# ---------------------------------------------------------------------------

class ReportStatusRequest(BaseModel):
    """Body for ``POST /license/report-status``."""
    serial_key: Optional[str] = Field(None, max_length=64)
    machine_id: Optional[str] = Field(None, max_length=128)
    event_type: str = Field(..., max_length=64,
                            description=(
                                "license_validation_skipped_no_internet | "
                                "license_validation_required | "
                                "license_switched_to_demo_due_to_validation_timeout"
                            ))
    message:    Optional[str] = Field("", max_length=500)


_CLIENT_REPORTABLE_EVENTS = {
    _evt.EVENT_LICENSE_VALIDATION_SKIPPED_NO_INTERNET,
    _evt.EVENT_LICENSE_VALIDATION_REQUIRED,
    _evt.EVENT_LICENSE_SWITCHED_TO_DEMO_TIMEOUT,
}


@router.post("/report-status")
def report_status(req: ReportStatusRequest, request: Request):
    """Log a client-side validation/offline event in the server's audit log.

    The endpoint never fails loudly — even if the event type is not in
    the allow-list, we respond 200 so the client does not blow up on a
    version mismatch.
    """
    try:
        ev_type = (req.event_type or "").strip()
        if ev_type not in _CLIENT_REPORTABLE_EVENTS:
            # Still log it (as an unknown client-side hint) — keeps forward
            # compatibility without polluting the canonical enum.
            ev_type = ev_type or "license_client_status"
        _evt.log_event(
            (req.serial_key or None),
            (req.machine_id or None),
            ev_type,
            message=(req.message or "")[:500],
            ip=_client_ip(request),
            actor="client",
        )
    except Exception:
        pass
    return {"success": True}


# ---------------------------------------------------------------------------
# Admin-driven endpoints (public by design; firewall in production).
# ---------------------------------------------------------------------------

@router.post("/generate", response_model=LicenseResponse,
             dependencies=[Depends(require_admin_api)])
def generate(req: GenerateRequest, request: Request):
    try:
        return svc.generate(
            license_type=req.license_type,
            days=req.days,
            customer_name=req.customer_name or "",
            customer_email=req.customer_email or "",
            notes=req.notes or "",
        )
    except svc.LicenseError as err:
        raise _convert(err)


@router.post("/disable", response_model=LicenseResponse,
             dependencies=[Depends(require_admin_api)])
def disable(req: DisableRequest, request: Request):
    try:
        return svc.disable_license(
            req.serial_key,
            reason=req.reason or "",
            actor=req.actor or "",
            ip=_client_ip(request),
        )
    except svc.LicenseError as err:
        raise _convert(err)


@router.post("/enable", response_model=LicenseResponse,
             dependencies=[Depends(require_admin_api)])
def enable(req: EnableRequest, request: Request):
    try:
        return svc.enable_license(
            req.serial_key,
            actor=req.actor or "",
            ip=_client_ip(request),
        )
    except svc.LicenseError as err:
        raise _convert(err)
