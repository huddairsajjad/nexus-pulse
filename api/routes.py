"""
Nexus-Pulse Enterprise Build
FastAPI Routes: Multi-Tenant Enterprise REST API & RBAC Protection
Integrates Multi-Tenancy Data Isolation, Super Admin Controls, Multi-Service Template Pool,
Inbox Rotator with Auto-Switching, Regional Working Hours Engine, IMAP Bounce Listener,
CAN-SPAM / GDPR Unsubscribe Compliance, Global Blacklist Manager, and Deliverability Analytics.
"""

import asyncio
import os
import json
import uuid
import time
import re
import threading
from datetime import datetime, timezone
import logging
from typing import Dict, Any, List, Optional
from fastapi import APIRouter, BackgroundTasks, HTTPException, Header, Depends, Query, Request
from fastapi.responses import FileResponse, Response, HTMLResponse
from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# Background Job Registry — tracks async scrape jobs per operator
# ---------------------------------------------------------------------------
_scrape_jobs: Dict[str, Dict[str, Any]] = {}
_scrape_jobs_lock = threading.Lock()


def _persist_job_mongo(doc: Dict[str, Any]) -> None:
    """Mirrors scrape job metadata cleanly to live MongoDB without blocking caller."""
    try:
        from database.mongo_engine import get_mongo_engine
        mongo = get_mongo_engine()
        if mongo and mongo.db is not None:
            payload = {k: v for k, v in doc.items() if k != "cancel_event"}
            mongo.db["scrape_jobs"].update_one(
                {"job_id": payload["job_id"]},
                {"$set": payload},
                upsert=True,
            )
    except Exception:
        pass


def _sanitize_public_site_url(raw_url: Any, recipient: Any = "") -> str:
    """Strips public webmail URLs like https://gmail.com from website_url display/export."""
    from core.outreach.blacklist_manager import is_public_email_domain
    import urllib.parse as _up_site

    raw = str(raw_url or "").strip()
    if raw:
        try:
            host = (_up_site.urlparse(raw if "://" in raw else f"https://{raw}").netloc or "").split(":")[0].lower().lstrip("www.")
            if host and is_public_email_domain(host):
                raw = ""
        except Exception:
            pass
    if not raw and "@" in str(recipient or ""):
        edom = str(recipient).split("@")[-1].strip().lower()
        if edom and not is_public_email_domain(edom):
            raw = f"https://{edom}"
    return raw


def _register_job(job_id: str, op_id: str) -> None:
    job_doc = {
        "job_id": job_id,
        "operator_id": op_id,
        "status": "RUNNING",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "completed_at": None,
        "result": None,
        "error": None,
        "cancelled": False,
    }
    with _scrape_jobs_lock:
        _scrape_jobs[job_id] = {**job_doc, "cancel_event": threading.Event()}
    _persist_job_mongo(job_doc)


def _update_job(job_id: str, **kwargs) -> None:
    snapshot = None
    with _scrape_jobs_lock:
        if job_id in _scrape_jobs:
            _scrape_jobs[job_id].update(kwargs)
            snapshot = dict(_scrape_jobs[job_id])
    if snapshot:
        _persist_job_mongo(snapshot)


def _get_job(job_id: str) -> Optional[Dict[str, Any]]:
    with _scrape_jobs_lock:
        local = _scrape_jobs.get(job_id)
        if local:
            return dict(local)
    try:
        from database.mongo_engine import get_mongo_engine
        mongo = get_mongo_engine()
        if mongo and mongo.db is not None:
            doc = mongo.db["scrape_jobs"].find_one({"job_id": job_id}, {"_id": 0})
            if doc:
                return dict(doc)
    except Exception:
        pass
    return {}


def _is_job_cancelled(job_id: str) -> bool:
    with _scrape_jobs_lock:
        job = _scrape_jobs.get(job_id)
        if job:
            ev = job.get("cancel_event")
            if job.get("cancelled") or (ev is not None and ev.is_set()):
                return True
    try:
        from database.mongo_engine import get_mongo_engine
        mongo = get_mongo_engine()
        if mongo and mongo.db is not None and mongo.is_live_mongo():
            doc = mongo.db["scrape_jobs"].find_one({"job_id": job_id}, {"cancelled": 1})
            if doc and doc.get("cancelled"):
                return True
    except Exception:
        pass
    return False


def _get_job_cancel_event(job_id: str) -> Optional[threading.Event]:
    with _scrape_jobs_lock:
        job = _scrape_jobs.get(job_id)
        return job.get("cancel_event") if job else None


def _prune_old_jobs(max_age_seconds: int = 7200) -> None:
    """Remove jobs older than max_age_seconds to prevent memory leak."""
    cutoff = datetime.now(timezone.utc).timestamp() - max_age_seconds
    with _scrape_jobs_lock:
        expired = [
            jid for jid, j in _scrape_jobs.items()
            if j.get("completed_at") and
            datetime.fromisoformat(j["completed_at"]).timestamp() < cutoff
        ]
        for jid in expired:
            del _scrape_jobs[jid]

from config.config_manager import get_config
from security.machine_fingerprint import generate_machine_fingerprint
from security.license_validator import load_or_initialize_license
from security.crypto_vault import get_crypto_vault
from core.agents.localization_engine import LocalizationEngine
from core.hygiene.zero_bounce_shield import get_hygiene_shield
from core.agents.scraper_agent import (
    DeepScraperAgent,
    SearchDiscoveryAgent,
    SerperAPIError,
    MissingSerperApiKeyError,
)
from core.outreach.dedup_engine import is_historically_seen, register_domain_seen
from core.outreach.mx_verifier import verify_mx_record
from database.deduplication_shield import get_dedup_shield
from database.db_engine import get_db_engine
from database.mongo_engine import get_mongo_engine
from vault.vault_manager import get_vault_manager
from core.orchestrator import NexusPulseOrchestrator

logger = logging.getLogger("nexus.api")

from auth.user_manager import get_user_manager
from auth.jwt_handler import decode_access_token
from core.outreach.approval_gate import get_approval_gate
from core.outreach.scheduler import get_scheduler
from core.outreach.dispatcher_worker import get_dispatcher_worker
from core.outreach.inbox_rotator import get_inbox_rotator
from core.outreach.reply_listener import get_reply_listener
from core.outreach.template_manager import get_template_manager
from core.outreach.blacklist_manager import get_blacklist_manager, is_public_email_domain, PUBLIC_EMAIL_DOMAINS
from core.agents.webform_agent import BackupWebFormAgent
from core.agents.followup_engine import get_followup_engine

router = APIRouter(prefix="/api", tags=["Nexus-Pulse Multi-Tenant Enterprise"])


# -------------------------------------------------------------
# RBAC & Tenant Authentication Dependencies
# -------------------------------------------------------------
def get_current_user(
    authorization: Optional[str] = Header(None),
    token: Optional[str] = Query(None)
) -> Dict[str, Any]:
    """
    Validates JWT session token from Authorization header or 'token' query param,
    and returns decoded payload.
    """
    raw_token = None
    if authorization:
        raw_token = authorization.replace("Bearer ", "").replace("bearer ", "").strip()
    elif token:
        raw_token = token.strip()

    if not raw_token:
        raise HTTPException(status_code=401, detail="Authentication required. Please provide a valid Bearer token or token query parameter.")

    payload = decode_access_token(raw_token)
    if not payload:
        raise HTTPException(status_code=401, detail="Invalid or expired session token.")

    # Ensure 'id' is mapped from 'sub'
    if "sub" in payload and "id" not in payload:
        payload["id"] = payload["sub"]
    # Ensure 'tenant_id' is always present in current_user for strict multi-tenant isolation
    if "tenant_id" not in payload or not payload["tenant_id"]:
        payload["tenant_id"] = payload.get("id") or payload.get("sub") or payload.get("username")

    # Synchronize live account flags (active status, expiry, mode access locks) from persistent storage
    try:
        uid = payload.get("id") or payload.get("sub")
        if uid:
            live_prof = get_user_manager().get_user_profile(str(uid))
            if live_prof:
                if int(live_prof.get("is_active", 1)) != 1:
                    raise HTTPException(status_code=403, detail="ACCOUNT_REVOKED: Your account access has been revoked.")
                payload["role"] = live_prof.get("role", payload.get("role", "operator"))
                payload["is_expired"] = bool(live_prof.get("is_expired", False))
                payload["has_active_plan"] = bool(live_prof.get("has_active_plan", False))
                payload["bluebook_access"] = bool(live_prof.get("bluebook_access", False))
                payload["linkedin_access"] = bool(live_prof.get("linkedin_access", False))
                payload["default_mode"] = live_prof.get("default_mode", "google")
                payload["trial_status"] = live_prof.get("trial_status", "active")
                payload["trial_active"] = live_prof.get("trial_active", 0)
                payload["trial_expires_at"] = live_prof.get("trial_expires_at")
                payload["subscription_status"] = live_prof.get("subscription_status", "none")
                payload["subscription_expires_at"] = live_prof.get("subscription_expires_at")
                payload["daily_scrape_quota"] = live_prof.get("daily_scrape_quota")
                payload["daily_send_quota"] = live_prof.get("daily_send_quota")
                payload["daily_scrapes_today"] = live_prof.get("daily_scrapes_today", 0)
                payload["daily_sends_today"] = live_prof.get("daily_sends_today", 0)
                payload["remaining_scrapes_today"] = live_prof.get("remaining_scrapes_today")
                payload["remaining_sends_today"] = live_prof.get("remaining_sends_today")
    except HTTPException:
        raise
    except Exception:
        pass
    return payload


def enforce_active_plan(current_user: Dict[str, Any]) -> None:
    """Blocks expired trial/plan operator accounts from executing dashboard operations (HTTP 403)."""
    if (current_user.get("role") or "").lower() == "admin":
        return
    if current_user.get("is_expired"):
        raise HTTPException(
            status_code=403,
            detail="TRIAL_EXPIRED: Your 2-day trial or subscription plan has expired. Please contact Admin to assign an active plan.",
        )


def enforce_mode_access(current_user: Dict[str, Any], workspace_mode: Optional[str]) -> str:
    """Enforces both active plan validity and per-operator mode access ('google', 'bluebook', 'linkedin')."""
    enforce_active_plan(current_user)
    from database.mongo_engine import normalize_workspace_mode
    mode = normalize_workspace_mode(workspace_mode)
    if (current_user.get("role") or "").lower() == "admin":
        return mode
    if mode == "bluebook" and not current_user.get("bluebook_access"):
        raise HTTPException(
            status_code=403,
            detail="MODE_LOCKED: The Bluebook mode is locked for your account. Request Admin to unlock Bluebook Access.",
        )
    if mode == "linkedin" and not current_user.get("linkedin_access"):
        raise HTTPException(
            status_code=403,
            detail="MODE_LOCKED: LinkedIn mode is locked for your account. Request Admin to unlock LinkedIn Access.",
        )
    return mode


def require_admin(current_user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    """
    Enforces Super Admin access for administrative endpoints.
    Blocks Operator tokens with HTTP 403 Forbidden.
    """
    if current_user.get("role") != "admin":
        raise HTTPException(
            status_code=403,
            detail="Forbidden: Administrative privileges required. Operator accounts cannot access this endpoint."
        )
    return current_user


# -------------------------------------------------------------
# Request & Response Schemas
# -------------------------------------------------------------
class LoginRequest(BaseModel):
    username: str
    password: str
    client_machine_id: Optional[str] = None


class SetupAdminRequest(BaseModel):
    username: str
    password: str
    full_name: str
    email: Optional[str] = None


class RegisterRequest(BaseModel):
    username: str
    password: str
    full_name: str
    role: Optional[str] = "operator"
    email: Optional[str] = None
    client_machine_id: Optional[str] = None


class PlanRequestPayload(BaseModel):
    plan_name: str
    duration_days: int
    price: float
    payment_method: Optional[str] = "MANUAL_INVOICE"
    notes: Optional[str] = None


class GoogleAuthRequest(BaseModel):
    credential: Optional[str] = None
    email: Optional[str] = None
    name: Optional[str] = None
    sub: Optional[str] = None
    refresh_token: Optional[str] = None
    access_token: Optional[str] = None
    device_id: Optional[str] = None


class ConfigUpdateRequest(BaseModel):
    target_country: Optional[str] = None
    target_city: Optional[str] = None
    industry_niche: Optional[str] = None
    ready_to_send: Optional[bool] = None
    search_depth: Optional[int] = None


class VerifyEmailRequest(BaseModel):
    email: str


class ApproveOutreachRequest(BaseModel):
    queue_id: str
    approver: Optional[str] = None
    edited_subject: Optional[str] = None
    edited_body: Optional[str] = None
    edited_recipient: Optional[str] = None
    edited_company_name: Optional[str] = None


class BatchApproveRequest(BaseModel):
    approver: Optional[str] = None


class RejectOutreachRequest(BaseModel):
    queue_id: str
    approver: Optional[str] = None


class DispatchHotReplyRequest(BaseModel):
    reply_id: str
    recipient: str
    response_body: str


class ToggleBypassRequest(BaseModel):
    bypass_window: bool = True


class DispatchNowRequest(BaseModel):
    bypass_window: Optional[bool] = True
    queue_id: Optional[str] = None
    limit: Optional[int] = None
    workspace_mode: Optional[str] = None
    edited_recipient: Optional[str] = None
    edited_subject: Optional[str] = None
    edited_body: Optional[str] = None
    edited_company_name: Optional[str] = None


class SimulateReplyRequest(BaseModel):
    sender_email: str
    subject: str
    body: str
    company_name: Optional[str] = None


class WebFormFormatRequest(BaseModel):
    lead_id: str
    company_name: str
    website_url: str
    niche: Optional[str] = "Commercial Construction"
    country: Optional[str] = "Germany"


class ScrapeRequest(BaseModel):
    region: Optional[str] = "Europe"
    country: str = "United Kingdom"
    city: Optional[str] = "London"
    niche: str = "Commercial Construction"
    max_results: Optional[int] = 10
    target_urls: Optional[List[str]] = None
    seed_urls: Optional[List[str]] = None
    workspace_mode: Optional[str] = "google"
    state: Optional[str] = ""
    linkedin_target_type: Optional[str] = "company"
    job_title: Optional[str] = ""


class MailboxCreateRequest(BaseModel):
    email_address: str
    display_name: str
    domain: Optional[str] = None
    daily_limit: Optional[int] = 45
    provider: Optional[str] = None
    workspace_mode: Optional[str] = "google"
    smtp_host: Optional[str] = ""
    smtp_port: Optional[int] = None
    smtp_security: Optional[str] = ""
    smtp_username: Optional[str] = ""
    smtp_password: Optional[str] = ""
    imap_host: Optional[str] = ""
    imap_port: Optional[int] = None
    imap_security: Optional[str] = ""
    imap_username: Optional[str] = ""
    imap_password: Optional[str] = ""
    webhook_url: Optional[str] = ""
    inbound_webhook_url: Optional[str] = ""
    oauth_client_id: Optional[str] = ""
    oauth_client_secret: Optional[str] = ""
    oauth_tenant_id: Optional[str] = ""


class MailboxUpdateRequest(BaseModel):
    email_address: Optional[str] = None
    display_name: Optional[str] = None
    domain: Optional[str] = None
    daily_limit: Optional[int] = None
    provider: Optional[str] = None
    workspace_mode: Optional[str] = None
    smtp_host: Optional[str] = None
    smtp_port: Optional[int] = None
    smtp_security: Optional[str] = None
    smtp_username: Optional[str] = None
    smtp_password: Optional[str] = None
    imap_host: Optional[str] = None
    imap_port: Optional[int] = None
    imap_security: Optional[str] = None
    imap_username: Optional[str] = None
    imap_password: Optional[str] = None
    webhook_url: Optional[str] = None
    inbound_webhook_url: Optional[str] = None
    oauth_client_id: Optional[str] = None
    oauth_client_secret: Optional[str] = None
    oauth_tenant_id: Optional[str] = None


class AdminProfileUpdateRequest(BaseModel):
    username: Optional[str] = None
    email: Optional[str] = None
    full_name: Optional[str] = None
    current_password: Optional[str] = None
    new_password: Optional[str] = None


class CreateOperatorRequest(BaseModel):
    username: str
    password: str
    full_name: str
    email: str
    device_lock_id: Optional[str] = None
    device_lock_enabled: Optional[bool] = True
    expiry_days: Optional[int] = 90
    daily_scrape_quota: Optional[int] = 200
    daily_send_quota: Optional[int] = 50
    bluebook_access: Optional[bool] = False
    linkedin_access: Optional[bool] = False
    subscription_status: Optional[str] = "none"


class ResetPasswordRequest(BaseModel):
    new_password: str


class ModifyQuotaRequest(BaseModel):
    extend_days: Optional[int] = None
    daily_scrape_quota: Optional[int] = None
    daily_send_quota: Optional[int] = None
    device_lock_id: Optional[str] = None
    device_lock_enabled: Optional[bool] = None
    bluebook_access: Optional[bool] = None
    linkedin_access: Optional[bool] = None
    subscription_status: Optional[str] = None
    expiry_date: Optional[str] = None


class ModeAccessToggleRequest(BaseModel):
    mode: str
    enabled: Optional[bool] = None


class OperatorBillingRequest(BaseModel):
    base_price: float
    duration_days: int


class InboundReplyWebhookRequest(BaseModel):
    model_config = {"extra": "allow"}
    mailbox_id: Optional[str] = ""
    user_id: Optional[str] = ""
    to_email: Optional[str] = ""
    from_email: Optional[Any] = ""
    sender_email: Optional[Any] = ""
    sender: Optional[Any] = ""
    subject: Optional[str] = "Re: Inquiry"
    body: Optional[Any] = ""
    bodyPreview: Optional[str] = ""
    text: Optional[str] = ""
    html: Optional[str] = ""
    in_reply_to: Optional[str] = ""
    references: Optional[str] = ""
    message_id: Optional[str] = ""
    internetMessageId: Optional[str] = ""
    receivedAt: Optional[str] = ""
    receivedDateTime: Optional[str] = ""
    secret: Optional[str] = ""


class UnblockLeadRequest(BaseModel):
    queue_id: str
    notes: Optional[str] = None


class UpdateLeadStatusRequest(BaseModel):
    queue_id: str
    status: str


class TemplateCreateRequest(BaseModel):
    title: str
    niche: str
    subject_template: str
    body_template: str
    is_default: Optional[bool] = False
    workspace_mode: Optional[str] = "google"


class TemplateUpdateRequest(BaseModel):
    title: Optional[str] = None
    niche: Optional[str] = None
    subject_template: Optional[str] = None
    body_template: Optional[str] = None
    is_default: Optional[bool] = None
    workspace_mode: Optional[str] = None


class BlacklistCreateRequest(BaseModel):
    pattern: str
    reason: Optional[str] = "Excluded Domain"


class UnsubscribeRequest(BaseModel):
    email: str
    token: Optional[str] = None


class LogActivityRequest(BaseModel):
    action: str
    detail: Optional[str] = None


# -------------------------------------------------------------
# 1. SUPER ADMIN: ROOT ACCESS, PROFILE & OPERATORS MANAGEMENT
# -------------------------------------------------------------
@router.get("/admin")
@router.get("/admin/")
def admin_root_dashboard(admin_user: Dict[str, Any] = Depends(require_admin)):
    """
    Root Admin Access checkpoint.
    Restricted to users with role='admin'. Regular operators get 403 Forbidden.
    """
    return {
        "status": "ACCESS_GRANTED",
        "role": admin_user.get("role"),
        "user_id": admin_user.get("id"),
        "username": admin_user.get("username"),
        "full_name": admin_user.get("full_name")
    }


@router.get("/admin/profile")
def get_admin_profile(admin_user: Dict[str, Any] = Depends(require_admin)):
    """Super Admin Profile inspector."""
    um = get_user_manager()
    admin_info = um.get_admin_user()
    if not admin_info:
        raise HTTPException(status_code=404, detail="Admin account record not found.")
    return admin_info


@router.put("/admin/profile")
def update_admin_profile(req: AdminProfileUpdateRequest, admin_user: Dict[str, Any] = Depends(require_admin)):
    """Allows Super Admin to update administrative profile and security credentials."""
    um = get_user_manager()
    admin_info = um.get_admin_user()
    if not admin_info:
        raise HTTPException(status_code=404, detail="Admin account not found.")

    res = um.update_admin_profile(
        admin_id=admin_info["id"],
        new_username=req.username,
        new_email=req.email,
        new_full_name=req.full_name,
        current_password=req.current_password,
        new_password=req.new_password
    )
    if not res.get("success"):
        raise HTTPException(status_code=400, detail=res.get("message", "Profile update failed."))
    return res


@router.get("/operators")
def list_all_operators(admin_user: Dict[str, Any] = Depends(require_admin)):
    """Returns list of paying operator accounts."""
    um = get_user_manager()
    return um.get_all_operators()


@router.post("/operators")
def create_new_operator(req: CreateOperatorRequest, admin_user: Dict[str, Any] = Depends(require_admin)):
    """Provisions a new paying operator account."""
    um = get_user_manager()
    try:
        res = um.create_operator_account(
            username=req.username,
            password=req.password,
            full_name=req.full_name,
            email=req.email,
            device_lock_id=req.device_lock_id,
            device_lock_enabled=req.device_lock_enabled if req.device_lock_enabled is not None else True,
            expiry_days=req.expiry_days or 2,
            daily_scrape_quota=req.daily_scrape_quota or 200,
            daily_send_quota=req.daily_send_quota or 50,
            bluebook_access=bool(req.bluebook_access),
            linkedin_access=bool(req.linkedin_access),
            subscription_status=req.subscription_status or "none",
        )
        return res
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/operators/{user_id}/toggle-status")
def toggle_operator_status(user_id: str, admin_user: Dict[str, Any] = Depends(require_admin)):
    """Revokes or enables access for an operator."""
    um = get_user_manager()
    try:
        return um.toggle_operator_status(user_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/operators/{user_id}/reset-password")
def reset_operator_password(user_id: str, req: ResetPasswordRequest, admin_user: Dict[str, Any] = Depends(require_admin)):
    """Resets credentials for an operator."""
    um = get_user_manager()
    try:
        return um.reset_operator_password(user_id, req.new_password)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.put("/operators/{user_id}/quotas")
def update_operator_quotas(user_id: str, req: ModifyQuotaRequest, admin_user: Dict[str, Any] = Depends(require_admin)):
    """Modifies quotas, device lock, mode access, and subscription period for an operator."""
    um = get_user_manager()
    try:
        return um.modify_license_and_quotas(
            user_id=user_id,
            extend_days=req.extend_days,
            daily_scrape_quota=req.daily_scrape_quota,
            daily_send_quota=req.daily_send_quota,
            device_lock_id=req.device_lock_id,
            device_lock_enabled=req.device_lock_enabled,
            bluebook_access=req.bluebook_access,
            linkedin_access=req.linkedin_access,
            subscription_status=req.subscription_status,
            expiry_date=req.expiry_date,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/operators/{user_id}/toggle-mode")
def toggle_operator_mode_access_route(user_id: str, req: ModeAccessToggleRequest, admin_user: Dict[str, Any] = Depends(require_admin)):
    """Admin button endpoint: grants or revokes Bluebook / LinkedIn mode access immediately in MongoDB."""
    um = get_user_manager()
    try:
        return um.toggle_operator_mode_access(
            user_id=user_id,
            mode=req.mode,
            enabled=req.enabled,
            admin_username=admin_user.get("username", "admin"),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/operators/{user_id}/reset-lock")
@router.post("/operators/{user_id}/reset-device-lock")
def reset_operator_device_lock(user_id: str, admin_user: Dict[str, Any] = Depends(require_admin)):
    """
    Clears the hardware/laptop device lock for an operator.
    Persists to live MongoDB and SQLite so their account re-binds cleanly on next login.
    """
    um = get_user_manager()
    try:
        return um.reset_operator_device_lock(user_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/operators/{user_id}")
def delete_operator(user_id: str, admin_user: Dict[str, Any] = Depends(require_admin)):
    """Permanently deletes an operator account. Master Administrator only."""
    um = get_user_manager()
    try:
        return um.delete_operator_account(user_id)
    except PermissionError as pe:
        raise HTTPException(status_code=403, detail=str(pe))
    except ValueError as ve:
        raise HTTPException(status_code=404, detail=str(ve))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# -------------------------------------------------------------
# 2. SUPER ADMIN: MANUAL BILLING CONTROLS
# -------------------------------------------------------------
@router.post("/operators/{user_id}/billing")
def apply_operator_billing(user_id: str, req: OperatorBillingRequest, admin_user: Dict[str, Any] = Depends(require_admin)):
    """
    Super Admin manual billing control:
    Accepts Base Price input, duration extenders (+30d, +90d, +180d, +1y),
    and applies automated 10% discount for 90-day plans.
    """
    um = get_user_manager()
    try:
        res = um.apply_operator_billing(
            operator_id=user_id,
            base_price=req.base_price,
            duration_days=req.duration_days,
            notes=req.notes,
            created_by=admin_user.get("username", "admin")
        )
        return res
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/operators/{user_id}/billing-history")
def get_operator_billing_history(user_id: str, admin_user: Dict[str, Any] = Depends(require_admin)):
    """Retrieves billing transaction history for a specific operator."""
    um = get_user_manager()
    return um.get_operator_billing_history(operator_id=user_id)


@router.get("/billing/all-history")
def get_all_billing_history(admin_user: Dict[str, Any] = Depends(require_admin)):
    """Returns billing audit transactions across all operators."""
    um = get_user_manager()
    return um.get_operator_billing_history(operator_id=None)


@router.post("/billing/request-plan")
def request_subscription_plan(req: PlanRequestPayload, current_user: Dict[str, Any] = Depends(get_current_user)):
    """
    Allows an operator hitting the paywall to submit a plan request
    (1 Month, 2 Months, 3 Months). Logs request into Admin Manual Billing.
    """
    um = get_user_manager()
    try:
        return um.submit_plan_request(
            user_id=current_user["id"],
            plan_name=req.plan_name,
            duration_days=req.duration_days,
            price=req.price,
            payment_method=req.payment_method or "MANUAL_INVOICE",
            notes=req.notes
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/billing/plan-requests")
def get_pending_plan_requests(admin_user: Dict[str, Any] = Depends(require_admin)):
    """Super Admin fetches all pending plan requests submitted by operators."""
    um = get_user_manager()
    return um.get_pending_plan_requests()


@router.post("/billing/plan-requests/{request_id}/approve")
def approve_plan_request(request_id: str, admin_user: Dict[str, Any] = Depends(require_admin)):
    """Super Admin approves a pending plan request and activates operator access."""
    um = get_user_manager()
    try:
        return um.approve_plan_request(request_id=request_id, approved_by=admin_user.get("username", "admin"))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/billing/plan-requests/{request_id}/reject")
def reject_plan_request(request_id: str, admin_user: Dict[str, Any] = Depends(require_admin)):
    """Super Admin rejects a pending plan request."""
    um = get_user_manager()
    try:
        return um.reject_plan_request(request_id=request_id, rejected_by=admin_user.get("username", "admin"))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# -------------------------------------------------------------
# 3. SUPER ADMIN: TELEMETRY & CLEAN DATABASE RESET
# -------------------------------------------------------------
@router.get("/licenses/telemetry")
def get_license_telemetry(admin_user: Dict[str, Any] = Depends(require_admin)):
    """Returns cryptographic hardware lock status and system telemetry."""
    fp = generate_machine_fingerprint()
    lic = load_or_initialize_license()
    um = get_user_manager()
    db_layer = "SQLite WAL Mode"
    try:
        mongo = get_mongo_engine()
        if mongo and mongo.is_live_mongo():
            db_layer = "MongoDB Atlas (Persistent)"
        elif mongo and mongo.is_mock:
            db_layer = "In-Memory Test (mongomock)"
    except Exception:
        pass
    return {
        "hardware_fingerprint": fp,
        "active_license": lic,
        "total_operators": len(um.get_all_operators()),
        "admin_configured": um.has_admin(),
        "database_layer": db_layer,
    }


@router.post("/database/reset-fresh")
def reset_fresh_database(admin_user: Dict[str, Any] = Depends(require_admin)):
    """
    System-wide Zero-Seed Reset Policy:
    Purges all test data, leads, mailboxes, and audit logs to restore a 100% clean production state.
    """
    um = get_user_manager()
    counts = um.purge_all_data()
    return {
        "success": True,
        "message": "Production database purged to 100% clean state.",
        "purged_records": counts
    }


# -------------------------------------------------------------
# 4. GLOBAL DOMAIN BLACKLIST MANAGER
# -------------------------------------------------------------
@router.get("/blacklist")
def get_blacklist_rules(current_user: Dict[str, Any] = Depends(require_admin)):
    """Lists registered global blacklist rules. Admin-only access."""
    mgr = get_blacklist_manager()
    return mgr.get_rules()


@router.post("/blacklist")
def add_blacklist_rule(req: BlacklistCreateRequest, admin_user: Dict[str, Any] = Depends(require_admin)):
    """Registers an excluded domain/pattern (e.g., *.gov, competitor.com)."""
    mgr = get_blacklist_manager()
    try:
        return mgr.add_rule(
            pattern=req.pattern,
            reason=req.reason or "Excluded Pattern",
            created_by=admin_user.get("username", "admin")
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.delete("/blacklist/{rule_id}")
def delete_blacklist_rule(rule_id: str, admin_user: Dict[str, Any] = Depends(require_admin)):
    """Removes a blacklist rule or suppression record."""
    mgr = get_blacklist_manager()
    removed = mgr.remove_rule(rule_id)
    if not removed:
        raise HTTPException(status_code=404, detail="Rule or suppression record not found.")
    return {"success": True, "deleted_rule_id": rule_id}


# -------------------------------------------------------------
# 5. MULTI-SERVICE TEMPLATE POOL
# -------------------------------------------------------------
@router.get("/templates")
def list_service_templates(
    workspace_mode: Optional[str] = Query(None),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Lists proposal templates belonging to the current tenant & workspace_mode."""
    mgr = get_template_manager()
    is_admin = current_user.get("role") == "admin"
    tenant_id = current_user.get("tenant_id") or current_user.get("id")
    op_id = current_user["id"] if current_user.get("role") == "operator" else None
    owner_u = (current_user.get("username") or "").strip().lower()
    return mgr.get_templates(
        operator_id=op_id,
        owner_username=owner_u,
        tenant_id=tenant_id,
        is_admin=is_admin,
        current_user=current_user,
        workspace_mode=workspace_mode,
    )


@router.post("/templates")
def create_service_template(req: TemplateCreateRequest, current_user: Dict[str, Any] = Depends(get_current_user)):
    """Composes and stores a new custom service proposal template."""
    mode = enforce_mode_access(current_user, req.workspace_mode)
    mgr = get_template_manager()
    tenant_id = current_user.get("tenant_id") or current_user.get("id")
    op_id = current_user["id"]
    owner_u = (current_user.get("username") or "").strip().lower()
    try:
        tpl_res = mgr.create_template(
            operator_id=op_id,
            title=req.title,
            niche=req.niche,
            subject_template=req.subject_template,
            body_template=req.body_template,
            is_default=req.is_default or False,
            owner_username=owner_u,
            tenant_id=tenant_id,
            workspace_mode=mode,
        )
        try:
            get_mongo_engine().log_audit_event(
                action="TEMPLATE_CREATED",
                operator_id=op_id,
                owner_username=owner_u,
                detail=f"Created template '{req.title}' ({req.niche})",
                tenant_id=tenant_id,
            )
        except Exception:
            pass
        return tpl_res
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.put("/templates/{template_id}")
def update_service_template(template_id: str, req: TemplateUpdateRequest, current_user: Dict[str, Any] = Depends(get_current_user)):
    """Updates an existing custom proposal template."""
    mgr = get_template_manager()
    is_admin = current_user.get("role") == "admin"
    tenant_id = current_user.get("tenant_id") or current_user.get("id")
    op_id = current_user["id"]
    owner_u = (current_user.get("username") or "").strip().lower()
    try:
        return mgr.update_template(
            template_id=template_id,
            operator_id=op_id,
            title=req.title,
            niche=req.niche,
            subject_template=req.subject_template,
            body_template=req.body_template,
            is_default=req.is_default,
            owner_username=owner_u,
            tenant_id=tenant_id,
            is_admin=is_admin,
            workspace_mode=req.workspace_mode,
        )
    except (ValueError, PermissionError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.delete("/templates/{template_id}")
def delete_service_template(template_id: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """Deletes a custom proposal template."""
    mgr = get_template_manager()
    is_admin = current_user.get("role") == "admin"
    tenant_id = current_user.get("tenant_id") or current_user.get("id")
    op_id = current_user["id"]
    owner_u = (current_user.get("username") or "").strip().lower()
    try:
        deleted = mgr.delete_template(
            template_id=template_id,
            operator_id=op_id,
            owner_username=owner_u,
            tenant_id=tenant_id,
            is_admin=is_admin,
        )
        if not deleted:
            raise HTTPException(status_code=404, detail="Template not found.")
        return {"success": True, "deleted_template_id": template_id}
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))


# -------------------------------------------------------------
# 6. AUTHENTICATION & SESSION ENDPOINTS
# -------------------------------------------------------------
@router.get("/auth/setup-status")
def get_system_setup_status():
    """Returns whether first-run master admin has been initialized."""
    um = get_user_manager()
    has_admin = um.has_admin()
    return {
        "initialized": has_admin,
        "admin_configured": has_admin,
        "mode": "PRODUCTION_OPERATIONAL" if has_admin else "FRESH_INSTALL_AWAITING_ADMIN_SETUP"
    }


@router.post("/auth/initialize-admin")
def initialize_master_admin(req: SetupAdminRequest):
    """Provisions first-run master admin on clean installation."""
    um = get_user_manager()
    try:
        return um.initialize_admin(
            username=req.username,
            password=req.password,
            full_name=req.full_name,
            email=req.email
        )
    except (ValueError, PermissionError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/auth/login")
def login_for_access_token(req: LoginRequest, request: Request):
    """Authenticates admin or operator credentials and returns JWT token."""
    um = get_user_manager()
    try:
        client_dev = (
            req.client_machine_id
            or request.headers.get("x-device-lock-id")
            or request.headers.get("x-machine-id")
        )
        auth_res = um.authenticate_user(req.username, req.password, client_machine_id=client_dev)
        if not auth_res:
            raise HTTPException(status_code=401, detail="Invalid username or password.")
        return auth_res
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))


@router.post("/auth/register")
def register_new_account(req: RegisterRequest, request: Request):
    """Registers an initial admin or new operator account and auto-authenticates."""
    um = get_user_manager()
    try:
        client_dev = (
            req.client_machine_id
            or request.headers.get("x-device-lock-id")
            or request.headers.get("x-machine-id")
        )
        reg_res = um.register_user(
            username=req.username,
            password=req.password,
            full_name=req.full_name,
            role=req.role or "operator",
            email=req.email
        )
        # If token was not issued directly (e.g. operator created), auto-authenticate to return token
        if "token" not in reg_res:
            auth_res = um.authenticate_user(req.username, req.password, client_machine_id=client_dev)
            if auth_res:
                reg_res["token"] = auth_res["token"]
                reg_res["access_token"] = auth_res["access_token"]
                reg_res["user"] = auth_res["user"]
        return reg_res
    except (ValueError, PermissionError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/auth/activate-trial")
def activate_free_trial(current_user: Dict[str, Any] = Depends(get_current_user)):
    """
    Activates the 2-Day Free Trial for the authenticated operator.
    Sets trial_active = 1, sets expiration to 48 hours from activation.
    """
    um = get_user_manager()
    try:
        return um.activate_user_trial(current_user["id"])
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/auth/google")
def google_oauth_authenticate(req: GoogleAuthRequest):
    """
    Self-Serve Google OAuth 2.0:
    Authenticates existing users or automatically provisions a 2-Day Free Trial
    for new users with refresh token storage and background renewal.
    """
    um = get_user_manager()
    email = (req.email or "").strip().lower()
    name = req.name
    sub = req.sub

    # If credential (Google ID token / JWT) provided, decode payload claims if email not set
    if req.credential and not email:
        try:
            import json
            import base64
            parts = req.credential.split(".")
            if len(parts) >= 2:
                payload_b64 = parts[1] + "=" * (-len(parts[1]) % 4)
                claims = json.loads(base64.urlsafe_b64decode(payload_b64.encode("utf-8")).decode("utf-8"))
                email = (claims.get("email") or "").strip().lower()
                name = name or claims.get("name")
                sub = sub or claims.get("sub")
        except Exception as e:
            logger.warning(f"[GOOGLE_AUTH] Could not decode credential payload: {e}")

    if not email:
        raise HTTPException(status_code=400, detail="Google authentication failed: Email address is required.")

    try:
        res = um.authenticate_or_register_google_user(
            email=email,
            name=name,
            google_id=sub,
            refresh_token=req.refresh_token,
            access_token=req.access_token,
            device_lock_id=req.device_id
        )
        return res
    except PermissionError as pe:
        raise HTTPException(status_code=403, detail=str(pe))
    except Exception as ex:
        raise HTTPException(status_code=400, detail=str(ex))


@router.get("/auth/google/url")
def get_google_oauth_url(redirect_uri: Optional[str] = None):
    """Generates Google OAuth 2.0 authorization URL for frontend redirect."""
    client_id = os.getenv("GOOGLE_CLIENT_ID", "nexus-pulse-google-client-id.apps.googleusercontent.com")
    target_redirect = redirect_uri or os.getenv("GOOGLE_REDIRECT_URI", "https://nexus-pulse.up.railway.app/login")
    scope = "openid email profile"
    url = f"https://accounts.google.com/o/oauth2/v2/auth?client_id={client_id}&redirect_uri={target_redirect}&response_type=code&scope={scope}&access_type=offline&prompt=consent"
    return {
        "url": url,
        "client_id": client_id
    }


@router.get("/auth/me")
def get_current_user_profile(current_user: Dict[str, Any] = Depends(get_current_user)):
    """Returns profile for currently authenticated session."""
    um = get_user_manager()
    profile = um.get_user_profile(current_user["id"])
    if profile:
        return profile
    return current_user


@router.get("/health")
def health_check():
    """Health and licensing telemetry endpoint."""
    try:
        fp = generate_machine_fingerprint()
        hardware_id = fp.get("machine_id", "CLOUD-NODE")
    except Exception:
        hardware_id = "CLOUD-NODE"

    try:
        lic = load_or_initialize_license()
        is_licensed = bool(lic[0]) if isinstance(lic, tuple) else bool(lic)
    except Exception:
        is_licensed = True

    try:
        um = get_user_manager()
        admin_init = um.has_admin()
    except Exception:
        admin_init = False

    return {
        "status": "HEALTHY",
        "system": "Nexus-Pulse Enterprise Lead Engine",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "hardware_id": hardware_id,
        "licensed": is_licensed,
        "admin_initialized": admin_init
    }


# -------------------------------------------------------------
# 7. PIPELINE & VISUAL KANBAN CRM
# -------------------------------------------------------------
@router.get("/kanban/leads")
def get_kanban_leads(
    current_user: Dict[str, Any] = Depends(get_current_user),
    operator_id: Optional[str] = Query(None),
    workspace_mode: Optional[str] = Query(None),
    include_archived: bool = Query(False),
):
    """
    Returns pipeline leads grouped by lifecycle status, partitioned by tenant AND workspace_mode.
    """
    db = get_db_engine()
    owner_u = (current_user.get("username") or "").strip().lower()
    op_id = current_user["id"]
    tenant_id = current_user.get("tenant_id") or current_user.get("id")
    is_admin = current_user.get("role") == "admin"

    # 1. Query persistent MongoDB Atlas first
    mongo_items = []
    live_mongo_active = False
    mongo = None
    try:
        from database.mongo_engine import get_mongo_engine
        mongo = get_mongo_engine()
        if mongo and mongo.db is not None:
            mongo_items = mongo.find_outreach_items(
                current_user=current_user,
                operator_id=operator_id,
                workspace_mode=workspace_mode,
            )
            live_mongo_active = mongo.is_live_mongo()
    except Exception as me:
        logger.warning(f"[KANBAN] MongoDB query notice: {me}")

    if live_mongo_active and mongo is not None:
        items = list(mongo_items)
        for _item in items:
            _st = (_item.get("status") or "").upper().strip()
            if _st in ("CLOSED", "CONVERTED", "WON"):
                has_reply_or_conv = bool(_item.get("replied_at") or _item.get("converted_at") or _item.get("reply_snippet"))
                if not has_reply_or_conv:
                    _item["status"] = "SENT"
                    _item["is_hot_lead"] = 0
                else:
                    _item["status"] = "CLOSED"
                    _item["is_hot_lead"] = 0
            elif _st in ("SENT", "DISPATCHED"):
                _item["status"] = "SENT"
                _item["is_hot_lead"] = 0

        lead_ids = [item["lead_id"] for item in items if item.get("lead_id")]
        lead_meta_map: Dict[str, Dict[str, Any]] = {}
        if lead_ids:
            try:
                scope_filter = mongo.build_scope_filter(current_user=current_user, operator_id=operator_id)
                lq: Dict[str, Any] = {"$or": [{"lead_id": {"$in": lead_ids}}, {"id": {"$in": lead_ids}}]}
                if scope_filter:
                    lq = {"$and": [lq, scope_filter]}
                for ld in mongo.db.leads.find(lq, {
                    "id": 1, "lead_id": 1, "quality_tag": 1, "priority_score": 1, "tech_stack": 1,
                    "website_url": 1, "phone_number": 1, "phone_numbers": 1, "workspace_mode": 1, "domain": 1,
                }):
                    _phones = ld.get("phone_numbers") or []
                    _ph = (ld.get("phone_number") or (_phones[0] if _phones else "") or "").strip() or "N/A"
                    _wurl = _sanitize_public_site_url(ld.get("website_url"), ld.get("domain") and f"a@{ld.get('domain')}" or "")
                    meta = {
                        "quality_tag": ld.get("quality_tag", "TIER-1-ESTIMATING"),
                        "priority_score": ld.get("priority_score", 85),
                        "tech_stack": ld.get("tech_stack") or [],
                        "website_url": _wurl,
                        "phone_number": _ph,
                        "workspace_mode": (ld.get("workspace_mode") or "google").strip().lower(),
                    }
                    if ld.get("lead_id"):
                        lead_meta_map[ld["lead_id"]] = meta
                    if ld.get("id"):
                        lead_meta_map[ld["id"]] = meta
            except Exception:
                pass

        for item in items:
            lid = item.get("lead_id")
            if lid and lid in lead_meta_map:
                item.setdefault("quality_tag", lead_meta_map[lid]["quality_tag"])
                item.setdefault("priority_score", lead_meta_map[lid]["priority_score"])
                if not item.get("tech_stack"):
                    item["tech_stack"] = lead_meta_map[lid]["tech_stack"]
                if not item.get("website_url"):
                    item["website_url"] = lead_meta_map[lid]["website_url"]
                if not item.get("phone_number") or item.get("phone_number") == "N/A":
                    item["phone_number"] = lead_meta_map[lid]["phone_number"]
                if not item.get("workspace_mode"):
                    item["workspace_mode"] = lead_meta_map[lid]["workspace_mode"]
            else:
                item.setdefault("quality_tag", "TIER-1-ESTIMATING")
                item.setdefault("priority_score", 85)
                item.setdefault("tech_stack", [])
            item["website_url"] = _sanitize_public_site_url(item.get("website_url"), item.get("recipient") or "")
            if not str(item.get("phone_number") or "").strip():
                item["phone_number"] = "N/A"
            else:
                import urllib.parse as _up_kb
                _ph_clean = _up_kb.unquote(str(item["phone_number"]).strip())
                if _ph_clean.lower().startswith("tel:"):
                    _ph_clean = _ph_clean[4:].strip()
                item["phone_number"] = _ph_clean or "N/A"
            if item.get("company_name"):
                item["company_name"] = re.sub(r'^(?:contact\s+us\s*[:\-–—]?\s*|contact\s+)', '', str(item["company_name"]).strip(), flags=re.IGNORECASE).strip() or item["company_name"]
            if not str(item.get("workspace_mode") or "").strip():
                item["workspace_mode"] = "google"
            _st_u = str(item.get("status") or "").upper().strip()
            item["is_archived"] = bool(_st_u == "ARCHIVED" or item.get("archived"))
        if not include_archived:
            items = [it for it in items if not it.get("is_archived") and str(it.get("status") or "").upper().strip() != "ARCHIVED"]
        return items

    # 2. Query local SQLite (for offline/test mode)
    with db.get_connection() as conn:
        if is_admin and operator_id:
            rows = conn.execute("""
                SELECT id, lead_id, channel, recipient, company_name, subject,
                       message_body, status, target_country, scheduled_for,
                       approved_by, sent_at, mailbox_used, operator_id, owner_username,
                       opened_at, bounced_at, bounce_reason, replied_at, reply_snippet, created_at,
                       COALESCE(industry_niche, 'Commercial Construction') as industry_niche,
                       COALESCE(industry_niche, 'Commercial Construction') as niche,
                       COALESCE(tenant_id, operator_id) as tenant_id,
                       COALESCE(workspace_mode, 'google') as workspace_mode,
                       COALESCE(website_url, '') as website_url,
                       COALESCE(phone_number, 'N/A') as phone_number
                FROM outreach_queue
                WHERE (tenant_id = ? OR operator_id = ? OR lower(owner_username) = ?)
                ORDER BY created_at DESC
            """, (operator_id, operator_id, operator_id.lower())).fetchall()
        elif is_admin:
            rows = conn.execute("""
                SELECT id, lead_id, channel, recipient, company_name, subject,
                       message_body, status, target_country, scheduled_for,
                       approved_by, sent_at, mailbox_used, operator_id, owner_username,
                       opened_at, bounced_at, bounce_reason, replied_at, reply_snippet, created_at,
                       COALESCE(industry_niche, 'Commercial Construction') as industry_niche,
                       COALESCE(industry_niche, 'Commercial Construction') as niche,
                       COALESCE(tenant_id, operator_id) as tenant_id,
                       COALESCE(workspace_mode, 'google') as workspace_mode,
                       COALESCE(website_url, '') as website_url,
                       COALESCE(phone_number, 'N/A') as phone_number
                FROM outreach_queue
                WHERE (
                    tenant_id IN (?, 'admin', 'global', '') OR tenant_id IS NULL OR
                    lower(owner_username) IN (?, 'admin', '') OR owner_username IS NULL OR
                    operator_id IN (?, 'admin', 'global', '') OR operator_id IS NULL
                )
                ORDER BY created_at DESC
            """, (tenant_id, owner_u, op_id)).fetchall()
        else:
            rows = conn.execute("""
                SELECT id, lead_id, channel, recipient, company_name, subject,
                       message_body, status, target_country, scheduled_for,
                       approved_by, sent_at, mailbox_used, operator_id, owner_username,
                       opened_at, bounced_at, bounce_reason, replied_at, reply_snippet, created_at,
                       COALESCE(industry_niche, 'Commercial Construction') as industry_niche,
                       COALESCE(industry_niche, 'Commercial Construction') as niche,
                       COALESCE(tenant_id, operator_id) as tenant_id,
                       COALESCE(workspace_mode, 'google') as workspace_mode,
                       COALESCE(website_url, '') as website_url,
                       COALESCE(phone_number, 'N/A') as phone_number
                FROM outreach_queue
                WHERE (tenant_id = ? OR lower(owner_username) = ? OR operator_id = ?)
                ORDER BY created_at DESC
            """, (tenant_id, owner_u, op_id)).fetchall()

        sql_items = [dict(r) for r in rows]

        # 3. Merge MongoDB items and SQLite items by ID
        items_by_id = {}
        for m_item in mongo_items:
            m_id = m_item.get("id") or m_item.get("queue_id")
            items_by_id[m_id] = m_item

        for s_item in sql_items:
            s_id = s_item.get("id") or s_item.get("queue_id")
            if s_id not in items_by_id:
                items_by_id[s_id] = s_item

        items = list(items_by_id.values())
        if workspace_mode:
            from database.mongo_engine import normalize_workspace_mode
            target_mode = normalize_workspace_mode(workspace_mode)
            items = [it for it in items if normalize_workspace_mode(it.get("workspace_mode")) == target_mode]

        # Normalize stage integrity:
        # - Never collapse distinct queue_ids just because recipient email was overridden to the same test address.
        # - Never mark un-replied leads as Converted (CLOSED requires replied_at, converted_at, or reply_snippet).
        # - Converted (CLOSED) leads must never retain is_hot_lead=1 (no simultaneous Hot Lead + Converted).
        for _item in items:
            _st = (_item.get("status") or "").upper().strip()
            if _st in ("CLOSED", "CONVERTED", "WON"):
                has_reply_or_conv = bool(_item.get("replied_at") or _item.get("converted_at") or _item.get("reply_snippet"))
                if not has_reply_or_conv:
                    _item["status"] = "SENT"
                    _item["is_hot_lead"] = 0
                else:
                    _item["status"] = "CLOSED"
                    _item["is_hot_lead"] = 0
            elif _st in ("SENT", "DISPATCHED"):
                _item["status"] = "SENT"
                _item["is_hot_lead"] = 0

        # Fetch tech stack and priority details from vault_leads if available
        lead_ids = [item["lead_id"] for item in items if item.get("lead_id")]
        lead_meta_map = {}
        if lead_ids:
            crypto = get_crypto_vault()
            placeholders = ",".join(["?"] * len(lead_ids))
            v_rows = conn.execute(f"SELECT id, quality_tag, priority_score, encrypted_payload FROM vault_leads WHERE id IN ({placeholders})", lead_ids).fetchall()
            for vr in v_rows:
                meta = {
                    "quality_tag": vr["quality_tag"],
                    "priority_score": vr["priority_score"],
                    "tech_stack": []
                }
                try:
                    decrypted = crypto.decrypt_json(vr["encrypted_payload"])
                    if decrypted and "tech_stack" in decrypted:
                        meta["tech_stack"] = decrypted["tech_stack"].get("raw_technologies", [])
                except Exception:
                    pass
                lead_meta_map[vr["id"]] = meta

        # Hydrate queue items with tech metadata + 4 core lead fields (never synthesize webmail as company website)
        _pub_webmail_doms = {"gmail.com", "googlemail.com", "yahoo.com", "ymail.com", "hotmail.com", "outlook.com", "live.com", "msn.com", "aol.com", "icloud.com"}
        mongo_lead_urls: Dict[str, str] = {}
        try:
            _ml_eng = get_mongo_engine()
            if _ml_eng and _ml_eng.db is not None and lead_ids:
                for _mld in _ml_eng.db.leads.find({"lead_id": {"$in": lead_ids}}, {"lead_id": 1, "website_url": 1, "domain": 1}):
                    _l_id = _mld.get("lead_id")
                    _l_dom = (_mld.get("domain") or "").strip().lower()
                    _l_url = _sanitize_public_site_url(_mld.get("website_url"), _l_dom and f"a@{_l_dom}" or "")
                    if _l_id and _l_url:
                        mongo_lead_urls[_l_id] = _l_url
        except Exception:
            pass
        for item in items:
            lid = item.get("lead_id")
            if lid and lid in lead_meta_map:
                item["quality_tag"] = lead_meta_map[lid]["quality_tag"]
                item["priority_score"] = lead_meta_map[lid]["priority_score"]
                item["tech_stack"] = lead_meta_map[lid]["tech_stack"]
            else:
                item.setdefault("quality_tag", "TIER-1-ESTIMATING")
                item.setdefault("priority_score", 85)
                item.setdefault("tech_stack", [])
            cur_site = _sanitize_public_site_url(item.get("website_url"), "")
            if not cur_site and lid in mongo_lead_urls:
                cur_site = mongo_lead_urls[lid]
            item["website_url"] = _sanitize_public_site_url(cur_site, item.get("recipient") or "")
            if not str(item.get("phone_number") or "").strip():
                item["phone_number"] = "N/A"
            if not str(item.get("workspace_mode") or "").strip():
                item["workspace_mode"] = "google"
            _st_u2 = str(item.get("status") or "").upper().strip()
            item["is_archived"] = bool(_st_u2 == "ARCHIVED" or item.get("archived"))

        if not include_archived:
            items = [it for it in items if not it.get("is_archived") and str(it.get("status") or "").upper().strip() != "ARCHIVED"]

        return items


# -------------------------------------------------------------
# 8. HUMAN APPROVAL GATE (OPERATOR & ADMIN ACCESS)
# -------------------------------------------------------------
@router.get("/outreach/pending")
def get_pending_outreach_approvals(
    workspace_mode: Optional[str] = Query(None),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Lists items held in the mandatory approval gate for this tenant & workspace_mode."""
    gate = get_approval_gate()
    is_admin = current_user.get("role") == "admin"
    tenant_id = current_user.get("tenant_id") or current_user.get("id")
    op_id = current_user["id"]
    owner_u = (current_user.get("username") or "").strip().lower()
    items = gate.get_pending_approvals(
        operator_id=op_id,
        owner_username=owner_u,
        tenant_id=tenant_id,
        is_admin=is_admin,
        current_user=current_user,
        workspace_mode=workspace_mode,
    )
    for it in items:
        if isinstance(it, dict):
            it["website_url"] = _sanitize_public_site_url(it.get("website_url"), it.get("recipient") or "")
    return items


@router.post("/outreach/approve")
def approve_outreach_item(req: ApproveOutreachRequest, current_user: Dict[str, Any] = Depends(get_current_user)):
    """Authorizes outreach item. Strictly scoped per user workspace."""
    enforce_active_plan(current_user)
    gate = get_approval_gate()
    tenant_id = current_user.get("tenant_id") or current_user.get("id")
    op_id = current_user["id"]
    owner_u = (current_user.get("username") or "").strip().lower()
    approver_name = req.approver or current_user.get("username", "operator")
    try:
        app_res = gate.approve_outreach_item(
            queue_id=req.queue_id,
            approver=approver_name,
            edited_subject=req.edited_subject,
            edited_body=req.edited_body,
            edited_recipient=req.edited_recipient,
            edited_company_name=req.edited_company_name,
            operator_id=op_id,
            owner_username=owner_u,
            tenant_id=tenant_id
        )
        try:
            get_mongo_engine().log_audit_event(
                action="OUTREACH_APPROVED",
                operator_id=op_id,
                owner_username=owner_u,
                detail=f"Approved queue_id={req.queue_id} recipient={app_res.get('recipient')}",
                tenant_id=tenant_id,
            )
        except Exception:
            pass
        return app_res
    except (ValueError, PermissionError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.delete("/outreach/queue/{queue_id}")
@router.delete("/outreach/{queue_id}")
def delete_outreach_item(queue_id: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """Permanently deletes a single lead item from the Approval Gate queue in 1 click."""
    gate = get_approval_gate()
    tenant_id = current_user.get("tenant_id") or current_user.get("id")
    op_id = current_user["id"]
    owner_u = (current_user.get("username") or "").strip().lower()
    try:
        return gate.delete_queue_item(queue_id, operator_id=op_id, owner_username=owner_u, tenant_id=tenant_id)
    except (ValueError, PermissionError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/outreach/unblock")
def unblock_outreach_item(req: UnblockLeadRequest, current_user: Dict[str, Any] = Depends(get_current_user)):
    """
    Unblocks a suppressed lead, clearing suppression/blacklist records
    and restoring it to PENDING_APPROVAL in the Human Approval Gate.
    """
    gate = get_approval_gate()
    tenant_id = current_user.get("tenant_id") or current_user.get("id")
    op_id = current_user["id"]
    owner_u = (current_user.get("username") or "").strip().lower()
    try:
        return gate.unblock_lead(req.queue_id, operator_id=op_id, owner_username=owner_u, tenant_id=tenant_id)
    except (ValueError, PermissionError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/outreach/purge-unapproved")
@router.delete("/outreach/purge-unapproved")
def purge_unapproved_gate(current_user: Dict[str, Any] = Depends(get_current_user)):
    """
    Clear Unapproved Gate:
    Wipes all pending/unapproved leads held in the Approval Gate in 1 click strictly for this user.
    """
    gate = get_approval_gate()
    tenant_id = current_user.get("tenant_id") or current_user.get("id")
    op_id = current_user["id"]
    owner_u = (current_user.get("username") or "").strip().lower()
    return gate.purge_unapproved_items(operator_id=op_id, owner_username=owner_u, tenant_id=tenant_id)


@router.post("/outreach/batch-approve")
def batch_approve_outreach(req: BatchApproveRequest, current_user: Dict[str, Any] = Depends(get_current_user)):
    """Batch approves all pending outreach items held in the gate for this tenant."""
    enforce_active_plan(current_user)
    gate = get_approval_gate()
    tenant_id = current_user.get("tenant_id") or current_user.get("id")
    op_id = current_user["id"]
    owner_u = (current_user.get("username") or "").strip().lower()
    approver_name = req.approver or current_user.get("username", "operator")
    return gate.batch_approve_all(approver=approver_name, operator_id=op_id, owner_username=owner_u, tenant_id=tenant_id)


@router.post("/outreach/reject")
def reject_outreach_item(req: RejectOutreachRequest, current_user: Dict[str, Any] = Depends(get_current_user)):
    """Rejects outreach item held in the gate."""
    gate = get_approval_gate()
    tenant_id = current_user.get("tenant_id") or current_user.get("id")
    op_id = current_user["id"]
    owner_u = (current_user.get("username") or "").strip().lower()
    approver_name = req.approver or current_user.get("username", "operator")
    try:
        return gate.reject_outreach_item(req.queue_id, approver=approver_name, operator_id=op_id, owner_username=owner_u, tenant_id=tenant_id)
    except (ValueError, PermissionError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/outreach/dispatch/{queue_id}")
def dispatch_approved_item(
    queue_id: str,
    bypass_window: Optional[bool] = Query(True),
    current_user: Dict[str, Any] = Depends(get_current_user)
):
    """
    Dispatches approved outreach item using an enrolled mailbox.
    Enforces active operator status, subscription validity, and daily send quota in MongoDB.
    Wraps execution in try/finally so the current user's engine status always
    resets cleanly from DISPATCHING back to RUNNING.
    """
    enforce_active_plan(current_user)
    gate = get_approval_gate()
    worker = get_dispatcher_worker()
    tenant_id = current_user.get("tenant_id") or current_user.get("id")
    op_id = current_user["id"]
    owner_u = (current_user.get("username") or "").strip().lower()

    # Pre-flight quota & account validity verification via MongoDB
    mongo = get_mongo_engine()
    quota_check = mongo.check_operator_dispatch_quota(
        operator_id=op_id,
        owner_username=owner_u,
        tenant_id=tenant_id,
        requested_count=1
    )
    if not quota_check.get("allowed"):
        is_blocked = ("EXPIRED" in quota_check.get("reason", "") or "REVOKED" in quota_check.get("reason", ""))
        raise HTTPException(
            status_code=403 if is_blocked else 400,
            detail=quota_check.get("reason", "Daily dispatch quota reached.")
        )

    dispatched_count = 0
    dispatch_res: Optional[Dict[str, Any]] = None
    worker.begin_tenant_dispatch(operator_id=op_id, owner_username=owner_u)
    try:
        res = gate.dispatch_approved_outreach(queue_id, operator_id=op_id, owner_username=owner_u, bypass_window=bool(bypass_window), tenant_id=tenant_id)
        dispatch_res = res
        if not res.get("success"):
            err_msg = res.get("message") or res.get("reason") or "Dispatch failed."
            raise HTTPException(status_code=400, detail=err_msg)
        dispatched_count = 1
        mongo.log_audit_event(
            action="DISPATCH",
            operator_id=op_id,
            owner_username=owner_u,
            detail=f"Dispatched outreach to {res.get('recipient')} via {res.get('dispatched_via')}",
            tenant_id=tenant_id
        )
        return res
    except (ValueError, PermissionError) as e:
        dispatch_res = {"success": False, "error": str(e)}
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        dispatch_res = {"success": False, "error": str(e)}
        raise HTTPException(status_code=500, detail=f"Dispatch failed: {str(e)}")
    finally:
        worker.end_tenant_dispatch(
            operator_id=op_id,
            owner_username=owner_u,
            dispatched_count=dispatched_count,
            last_result=dispatch_res,
        )


@router.post("/outreach/dispatch-now")
def dispatch_now_trigger(
    req: Optional[DispatchNowRequest] = None,
    current_user: Dict[str, Any] = Depends(get_current_user)
):
    """
    Manual / Weekend Override Trigger:
    Forces immediate queue dispatch across eligible leads strictly for the current user's tenant.
    Enforces active operator status, subscription validity, and daily send quota in MongoDB.
    Wraps dispatch execution in try/finally so the user's engine status always resets cleanly
    from DISPATCHING back to RUNNING even on error or timeout.
    """
    enforce_active_plan(current_user)
    gate = get_approval_gate()
    worker = get_dispatcher_worker()
    tenant_id = current_user.get("tenant_id") or current_user.get("id")
    op_id = current_user["id"]
    owner_u = (current_user.get("username") or "").strip().lower()
    effective_bypass = True if req is None or req.bypass_window is None else bool(req.bypass_window)
    limit = req.limit if req else None
    req_mode = req.workspace_mode if (req and req.workspace_mode) else None

    # Pre-flight quota & account validity verification via MongoDB
    mongo = get_mongo_engine()
    requested_cnt = limit if (limit and limit > 0) else 50
    quota_check = mongo.check_operator_dispatch_quota(
        operator_id=op_id,
        owner_username=owner_u,
        tenant_id=tenant_id,
        requested_count=requested_cnt
    )
    if not quota_check.get("allowed"):
        is_blocked = ("EXPIRED" in quota_check.get("reason", "") or "REVOKED" in quota_check.get("reason", ""))
        raise HTTPException(
            status_code=403 if is_blocked else 400,
            detail=quota_check.get("reason", "Daily dispatch quota reached.")
        )

    remaining_quota = quota_check.get("remaining_quota", requested_cnt)
    if limit is not None:
        limit = min(limit, remaining_quota)
    else:
        limit = remaining_quota

    dispatched_count = 0
    dispatch_res: Optional[Dict[str, Any]] = None

    worker.begin_tenant_dispatch(operator_id=op_id, owner_username=owner_u)
    try:
        if req and req.queue_id:
            try:
                if any(v is not None for v in (req.edited_recipient, req.edited_subject, req.edited_body, req.edited_company_name)):
                    gate.approve_outreach_item(
                        queue_id=req.queue_id,
                        approver=owner_u or "operator",
                        edited_subject=req.edited_subject,
                        edited_body=req.edited_body,
                        edited_recipient=req.edited_recipient,
                        edited_company_name=req.edited_company_name,
                        operator_id=op_id,
                        owner_username=owner_u,
                        tenant_id=tenant_id,
                    )
                res = gate.dispatch_approved_outreach(req.queue_id, operator_id=op_id, owner_username=owner_u, bypass_window=effective_bypass, tenant_id=tenant_id)
                dispatch_res = res
                if not res.get("success"):
                    err_msg = res.get("message") or res.get("reason") or "Dispatch failed."
                    raise HTTPException(status_code=400, detail=err_msg)
                dispatched_count = 1
                mongo.log_audit_event(
                    action="DISPATCH",
                    operator_id=op_id,
                    owner_username=owner_u,
                    detail=f"Dispatched outreach to {res.get('recipient')} via {res.get('dispatched_via')}",
                    tenant_id=tenant_id
                )
                return {
                    "success": True,
                    "dispatched_count": 1,
                    "items": [res],
                    "bypass_window": effective_bypass
                }
            except (ValueError, PermissionError) as e:
                dispatch_res = {"success": False, "error": str(e)}
                raise HTTPException(status_code=400, detail=str(e))

        res = gate.dispatch_ready_queue(bypass_window=effective_bypass, operator_id=op_id, owner_username=owner_u, limit=limit, workspace_mode=req_mode)
        dispatch_res = res
        dispatched_count = int(res.get("dispatched_count", 0))
        if dispatched_count > 0:
            mongo.log_audit_event(
                action="DISPATCH",
                operator_id=op_id,
                owner_username=owner_u,
                detail=f"Batch dispatched {dispatched_count} outreach items",
                tenant_id=tenant_id
            )
        return res
    except HTTPException:
        raise
    except Exception as e:
        dispatch_res = {"success": False, "error": str(e)}
        raise HTTPException(status_code=500, detail=f"Dispatch failed: {str(e)}")
    finally:
        worker.end_tenant_dispatch(
            operator_id=op_id,
            owner_username=owner_u,
            dispatched_count=dispatched_count,
            last_result=dispatch_res,
        )


@router.get("/dispatcher/status")
def get_dispatcher_status(current_user: Dict[str, Any] = Depends(get_current_user)):
    """Provides live telemetry and status of the dispatch worker strictly scoped to the current user."""
    worker = get_dispatcher_worker()
    op_id = current_user["id"]
    owner_u = (current_user.get("username") or "").strip().lower()
    is_admin = current_user.get("role") == "admin"
    return worker.get_telemetry(operator_id=op_id, owner_username=owner_u, is_admin=is_admin)


@router.post("/dispatcher/toggle-bypass")
def toggle_dispatcher_bypass(
    req: ToggleBypassRequest,
    current_user: Dict[str, Any] = Depends(get_current_user)
):
    """Enables or disables 24/7 bypass window mode scoped to the current user's workspace."""
    if current_user.get("role") != "admin":
        if int(current_user.get("is_active", 1)) != 1:
            raise HTTPException(status_code=403, detail="Operator account access has been revoked.")
    worker = get_dispatcher_worker()
    op_id = current_user["id"]
    owner_u = (current_user.get("username") or "").strip().lower()
    effective_val = worker.set_bypass_window(req.bypass_window, operator_id=op_id, owner_username=owner_u)
    return {
        "success": True,
        "bypass_window": effective_val,
        "message": f"Dispatch engine bypass window set to: {effective_val}"
    }


@router.post("/dispatcher/run-now")
async def trigger_dispatcher_run_now(
    req: Optional[DispatchNowRequest] = None,
    current_user: Dict[str, Any] = Depends(get_current_user)
):
    """Triggers an immediate dispatcher execution cycle strictly scoped to the current user's workspace."""
    enforce_active_plan(current_user)
    worker = get_dispatcher_worker()
    op_id = current_user["id"]
    owner_u = (current_user.get("username") or "").strip().lower()
    bypass = True if req is None or req.bypass_window is None else bool(req.bypass_window)
    res = await worker.execute_cycle(bypass_window=bypass, operator_id=op_id, owner_username=owner_u)
    return res


@router.get("/scheduler/timezones")
def get_target_timezone_preview(
    country: Optional[str] = Query(None),
    domain: Optional[str] = Query(None),
    bypass_window: bool = Query(False)
):
    """
    Regional Working Hours Engine:
    If a specific country is queried (and not 'all'), returns target local time for that country.
    If no country or 'all' is requested, returns multi-hub telemetry for live header clocks.
    """
    scheduler = get_scheduler()
    if country and country.strip().lower() not in ("all", "", "none"):
        return scheduler.get_target_local_time(country=country, domain=domain, bypass_window=bypass_window)

    de = scheduler.get_target_local_time("Germany", domain=domain, bypass_window=bypass_window)
    uk = scheduler.get_target_local_time("United Kingdom", domain=domain, bypass_window=bypass_window)
    us = scheduler.get_target_local_time("United States", domain=domain, bypass_window=bypass_window)
    uae = scheduler.get_target_local_time("United Arab Emirates", domain=domain, bypass_window=bypass_window)
    sg = scheduler.get_target_local_time("Singapore", domain=domain, bypass_window=bypass_window)
    au = scheduler.get_target_local_time("Australia", domain=domain, bypass_window=bypass_window)

    return {
        "germany": de,
        "united_kingdom": uk,
        "united_states": us,
        "uae": uae,
        "singapore": sg,
        "australia": au,
        # Default top-level fields for backward compatibility
        "country": de["country"],
        "resolved_country": de["resolved_country"],
        "timezone_code": de["timezone_code"],
        "utc_offset_hours": de["utc_offset_hours"],
        "current_local_time": de["current_local_time"],
        "current_local_hour": de["current_local_hour"],
        "is_in_send_window": de["is_in_send_window"],
        "is_weekday": de["is_weekday"],
        "window_description": de["window_description"],
        "global_window": "09:00 - 17:00 Local Recipient Time (Mon-Fri)"
    }


# -------------------------------------------------------------
# 9. INBOX ROTATOR (MULTI-TENANT ENROLLMENT & LOAD BALANCING)
# -------------------------------------------------------------
@router.get("/mailboxes/m365/defaults")
def get_m365_oauth_defaults(
    email: Optional[str] = Query(None),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Returns effective saved/server Microsoft 365 OAuth defaults without leaking secrets."""
    from core.outreach.m365_graph import resolve_m365_defaults
    saved_mb = None
    try:
        mongo = get_mongo_engine()
        if mongo and mongo.db is not None:
            mbs = mongo.find_mailboxes(current_user=current_user, include_secrets=False)
            saved_mb = next(
                (m for m in mbs if (m.get("provider") or "").lower() == "microsoft365" and (m.get("oauth_client_id") or m.get("oauth_tenant_id"))),
                next((m for m in mbs if (m.get("provider") or "").lower() == "microsoft365"), None),
            )
    except Exception:
        saved_mb = None
    return resolve_m365_defaults(email or (saved_mb or {}).get("email_address", ""), saved_mb)


@router.get("/outreach/mailboxes")
@router.get("/mailboxes")
def list_enrolled_mailboxes(
    workspace_mode: Optional[str] = Query(None),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Returns sending mailboxes strictly scoped per user workspace & workspace_mode."""
    rotator = get_inbox_rotator()
    is_admin = current_user.get("role") == "admin"
    tenant_id = current_user.get("tenant_id") or current_user.get("id")
    target_op = current_user["id"]
    owner_u = (current_user.get("username") or "").strip().lower()
    return rotator.get_all_mailboxes_status(
        operator_id=target_op,
        owner_username=owner_u,
        tenant_id=tenant_id,
        is_admin=is_admin,
        current_user=current_user,
        workspace_mode=workspace_mode,
    )


@router.post("/mailboxes")
def enroll_mailbox(req: MailboxCreateRequest, current_user: Dict[str, Any] = Depends(get_current_user)):
    """Enrolls a Google/Gmail, Microsoft 365, or Custom SMTP mailbox profile into MongoDB + rotator."""
    enforce_active_plan(current_user)
    rotator = get_inbox_rotator()
    tenant_id = current_user.get("tenant_id") or current_user.get("id")
    op_id = current_user["id"]
    owner_u = (current_user.get("username") or "").strip().lower()
    from core.outreach.inbox_rotator import detect_mailbox_provider, validate_mailbox_provider_email_isolation
    det_prov = detect_mailbox_provider(req.email_address, req.provider, req.smtp_host or "", webhook_url=req.webhook_url or "")
    eff_webhook = (req.webhook_url or "").strip()
    eff_inbound_wh = (req.inbound_webhook_url or "").strip()
    if eff_webhook and not eff_webhook.startswith("https://"):
        raise HTTPException(status_code=400, detail="Webhook URL must be a valid HTTPS endpoint (starting with https://).")
    if eff_inbound_wh and not eff_inbound_wh.startswith("https://"):
        raise HTTPException(status_code=400, detail="Inbound Sync Pull URL must be a valid HTTPS endpoint (starting with https://).")
    try:
        validate_mailbox_provider_email_isolation(
            email_address=req.email_address,
            provider=det_prov,
            smtp_host=req.smtp_host or "",
            imap_host=req.imap_host or "",
            webhook_url=eff_webhook,
        )
        mb_res = rotator.enroll_mailbox(
            email_address=req.email_address,
            display_name=req.display_name,
            domain=req.domain,
            daily_limit=req.daily_limit or 45,
            operator_id=op_id,
            owner_username=owner_u,
            smtp_host="graph.microsoft.com" if det_prov == "microsoft365" else (req.smtp_host or ""),
            smtp_port=443 if det_prov == "microsoft365" else (req.smtp_port if req.smtp_port is not None else (587 if det_prov == "google" else 0)),
            smtp_username=req.smtp_username or req.email_address,
            smtp_password=req.smtp_password or "",
            imap_host=(
                "outlook.office365.com"
                if (det_prov == "microsoft365" and (req.imap_host or "").strip() and "gmail" not in (req.imap_host or "").lower())
                else ("graph.microsoft.com" if det_prov == "microsoft365" else (req.imap_host or ""))
            ),
            imap_port=(
                req.imap_port
                if (det_prov == "microsoft365" and req.imap_port in (993, 143))
                else (443 if det_prov == "microsoft365" else (req.imap_port if req.imap_port is not None else 993))
            ),
            imap_username=req.imap_username or req.email_address,
            imap_password=req.imap_password or "",
            webhook_url=eff_webhook,
            inbound_webhook_url=eff_inbound_wh,
            tenant_id=tenant_id,
            provider=det_prov,
            workspace_mode=req.workspace_mode or "google",
            oauth_client_id=req.oauth_client_id or "",
            oauth_client_secret=req.oauth_client_secret or "",
            oauth_tenant_id=req.oauth_tenant_id or "",
            smtp_security=req.smtp_security or "",
            imap_security=req.imap_security or "",
        )
        try:
            get_mongo_engine().log_audit_event(
                action="MAILBOX_ENROLLED",
                operator_id=op_id,
                owner_username=owner_u,
                detail=f"Enrolled mailbox {mb_res.get('email_address')}",
                tenant_id=tenant_id,
            )
        except Exception:
            pass
        return mb_res
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.put("/mailboxes/{mailbox_id}")
def update_mailbox(mailbox_id: str, req: MailboxUpdateRequest, current_user: Dict[str, Any] = Depends(get_current_user)):
    """Updates configuration for an enrolled mailbox."""
    db = get_db_engine()
    is_admin = current_user.get("role") == "admin"
    tenant_id = current_user.get("tenant_id") or current_user.get("id")
    op_id = current_user["id"]
    owner_u = (current_user.get("username") or "").strip().lower()

    existing = None
    with db.get_connection() as conn:
        row = conn.execute("SELECT id, operator_id, owner_username, email_address, COALESCE(tenant_id, operator_id) as tenant_id, COALESCE(provider, '') as provider FROM mailbox_rotator WHERE id = ?", (mailbox_id,)).fetchone()
        if row:
            existing = dict(row)
        else:
            # Check MongoDB Atlas if missing from SQLite
            try:
                from database.mongo_engine import get_mongo_engine
                mongo = get_mongo_engine()
                if mongo and mongo.db is not None:
                    doc = mongo.db.mailboxes.find_one({"$or": [{"id": mailbox_id}, {"mailbox_id": mailbox_id}]})
                    if doc:
                        existing = {
                            "id": doc.get("id") or doc.get("mailbox_id"),
                            "operator_id": doc.get("operator_id", ""),
                            "owner_username": doc.get("owner_username", ""),
                            "email_address": doc.get("email_address", ""),
                            "provider": doc.get("provider", ""),
                            "tenant_id": doc.get("tenant_id") or doc.get("operator_id", "")
                        }
            except Exception:
                pass

        if not existing:
            raise HTTPException(status_code=404, detail="Mailbox not found.")

        ex_owner = (existing["owner_username"] or "").strip().lower()
        ex_op = (existing["operator_id"] or "").strip()
        ex_tenant = (existing["tenant_id"] or ex_op).strip()

        is_owner = bool(
            is_admin or
            ex_op == op_id or
            ex_owner == owner_u or
            ex_tenant == tenant_id or
            ex_op == tenant_id or
            ex_tenant == op_id
        )
        if not is_owner:
            raise HTTPException(status_code=403, detail="Forbidden: You can only edit your own mailboxes.")

        fields = []
        values = []
        mongo_updates = {}
        if req.email_address is not None:
            fields.append("email_address = ?"); values.append(req.email_address.strip())
            mongo_updates["email_address"] = req.email_address.strip()
        if req.display_name is not None:
            fields.append("display_name = ?"); values.append(req.display_name.strip())
            mongo_updates["display_name"] = req.display_name.strip()
        if req.domain is not None:
            fields.append("domain = ?"); values.append(req.domain.strip())
            mongo_updates["domain"] = req.domain.strip()
        if req.daily_limit is not None:
            fields.append("daily_limit = ?"); values.append(req.daily_limit)
            mongo_updates["daily_limit"] = req.daily_limit
        if req.provider is not None:
            fields.append("provider = ?"); values.append(req.provider.strip().lower())
            mongo_updates["provider"] = req.provider.strip().lower()
        if req.workspace_mode is not None:
            wm = req.workspace_mode.strip().lower()
            fields.append("workspace_mode = ?"); values.append(wm)
            mongo_updates["workspace_mode"] = wm
        if req.smtp_host is not None:
            fields.append("smtp_host = ?"); values.append(req.smtp_host.strip())
            mongo_updates["smtp_host"] = req.smtp_host.strip()
        if req.smtp_port is not None:
            fields.append("smtp_port = ?"); values.append(req.smtp_port)
            mongo_updates["smtp_port"] = req.smtp_port
        if req.smtp_username is not None:
            fields.append("smtp_username = ?"); values.append(req.smtp_username.strip())
            mongo_updates["smtp_username"] = req.smtp_username.strip()
        if req.smtp_password is not None and req.smtp_password.strip() and req.smtp_password.strip() != "[REDACTED]":
            fields.append("smtp_password = ?"); values.append(req.smtp_password.strip())
            mongo_updates["smtp_password"] = req.smtp_password.strip()
            if req.imap_password is None or not str(req.imap_password).strip():
                fields.append("imap_password = ?"); values.append(req.smtp_password.strip())
                mongo_updates["imap_password"] = req.smtp_password.strip()
        if req.imap_host is not None:
            fields.append("imap_host = ?"); values.append(req.imap_host.strip())
            mongo_updates["imap_host"] = req.imap_host.strip()
        if req.imap_port is not None:
            fields.append("imap_port = ?"); values.append(req.imap_port)
            mongo_updates["imap_port"] = req.imap_port
        if req.imap_username is not None:
            fields.append("imap_username = ?"); values.append(req.imap_username.strip())
            mongo_updates["imap_username"] = req.imap_username.strip()
        if req.imap_password is not None and req.imap_password.strip() and req.imap_password.strip() != "[REDACTED]":
            fields.append("imap_password = ?"); values.append(req.imap_password.strip())
            mongo_updates["imap_password"] = req.imap_password.strip()
        if req.smtp_security is not None and req.smtp_security.strip():
            mongo_updates["smtp_security"] = req.smtp_security.strip().lower()
        if req.imap_security is not None and req.imap_security.strip():
            mongo_updates["imap_security"] = req.imap_security.strip().lower()
        if req.oauth_client_id is not None and req.oauth_client_id.strip():
            mongo_updates["oauth_client_id"] = req.oauth_client_id.strip()
        if req.oauth_client_secret is not None and req.oauth_client_secret.strip() and req.oauth_client_secret.strip() != "[REDACTED]":
            mongo_updates["oauth_client_secret"] = req.oauth_client_secret.strip()
        if req.oauth_tenant_id is not None and req.oauth_tenant_id.strip():
            mongo_updates["oauth_tenant_id"] = req.oauth_tenant_id.strip()

        eff_upd_prov = (req.provider or existing.get("provider") or "").strip().lower()
        if eff_upd_prov == "gmail":
            eff_upd_prov = "google"
        eff_upd_email = (req.email_address if req.email_address is not None else existing.get("email_address") or "").strip()
        try:
            from core.outreach.inbox_rotator import detect_mailbox_provider as _det_u, validate_mailbox_provider_email_isolation as _val_iso
            eff_upd_prov = _det_u(eff_upd_email, eff_upd_prov, req.smtp_host or "", req.webhook_url or "")
            _val_iso(
                email_address=eff_upd_email,
                provider=eff_upd_prov,
                smtp_host=req.smtp_host or "",
                imap_host=req.imap_host or "",
                webhook_url=req.webhook_url or "",
            )
        except ValueError as ve:
            raise HTTPException(status_code=400, detail=str(ve))

        if req.provider is not None:
            mongo_updates["provider"] = eff_upd_prov
            if "provider = ?" in fields:
                idx_p = fields.index("provider = ?")
                values[idx_p] = eff_upd_prov

        if eff_upd_prov != "google":
            if "gmail.com" in str(mongo_updates.get("smtp_host", "")).lower():
                mongo_updates["smtp_host"] = "graph.microsoft.com" if eff_upd_prov == "microsoft365" else ""
                if "smtp_host = ?" in fields:
                    values[fields.index("smtp_host = ?")] = mongo_updates["smtp_host"]
            if "gmail.com" in str(mongo_updates.get("imap_host", "")).lower():
                mongo_updates["imap_host"] = "graph.microsoft.com" if eff_upd_prov == "microsoft365" else ""
                if "imap_host = ?" in fields:
                    values[fields.index("imap_host = ?")] = mongo_updates["imap_host"]

        if req.inbound_webhook_url is not None:
            inb_val = req.inbound_webhook_url.strip()
            if inb_val and not inb_val.startswith("https://"):
                raise HTTPException(status_code=400, detail="Inbound Sync Pull URL must be a valid HTTPS endpoint (starting with https://).")
            mongo_updates["inbound_webhook_url"] = inb_val

        if req.webhook_url is not None:
            wh_val = req.webhook_url.strip()
            if wh_val and not wh_val.startswith("https://"):
                raise HTTPException(status_code=400, detail="Webhook URL must be a valid HTTPS endpoint (starting with https://).")
            fields.append("webhook_url = ?"); values.append(wh_val)
            mongo_updates["webhook_url"] = wh_val
            if eff_upd_prov == "microsoft365":
                mongo_updates["transport_mode"] = "M365_WEBHOOK_443" if wh_val else "M365_HTTPS_443"
            elif eff_upd_prov == "custom_smtp":
                mongo_updates["transport_mode"] = "CUSTOM_WEBHOOK_443" if wh_val else "AUTO_SMTP_IMAP"
        elif eff_upd_prov == "microsoft365":
            mongo_updates.setdefault("transport_mode", "M365_HTTPS_443")
        elif eff_upd_prov == "custom_smtp":
            mongo_updates.setdefault("transport_mode", "AUTO_SMTP_IMAP")

        if not fields and not mongo_updates:
            raise HTTPException(status_code=400, detail="No fields provided to update.")

        if fields:
            values.append(mailbox_id)
            conn.execute(f"UPDATE mailbox_rotator SET {', '.join(fields)} WHERE id = ?", values)
            conn.commit()

    if mongo_updates:
        try:
            from database.mongo_engine import get_mongo_engine
            mongo = get_mongo_engine()
            mongo.db["mailboxes"].update_one(
                {"$or": [{"id": mailbox_id}, {"mailbox_id": mailbox_id}]},
                {"$set": {**mongo_updates, "updated_at": datetime.now(timezone.utc).isoformat()}}
            )
            mongo.log_audit_event(
                action="MAILBOX_UPDATED",
                operator_id=op_id,
                owner_username=owner_u,
                detail=f"Updated mailbox {mailbox_id}",
                tenant_id=tenant_id,
            )
        except Exception:
            pass

    return {
        "success": True,
        "id": mailbox_id,
        "email_address": eff_upd_email,
        "provider": eff_upd_prov,
        "workspace_mode": mongo_updates.get("workspace_mode"),
        "webhook_url": mongo_updates.get("webhook_url"),
        "inbound_webhook_url": mongo_updates.get("inbound_webhook_url"),
        "message": "Mailbox updated successfully.",
    }


@router.post("/mailboxes/{mailbox_id}/test")
@router.post("/outreach/mailboxes/{mailbox_id}/test")
def test_mailbox_connection(mailbox_id: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """Tests HTTPS Webhook, IMAP SSL (993), and SMTP connectivity for a mailbox owned by the current user."""
    import imaplib
    import smtplib
    import urllib.request
    db = get_db_engine()
    is_admin = current_user.get("role") == "admin"
    tenant_id = current_user.get("tenant_id") or current_user.get("id")
    op_id = current_user["id"]
    owner_u = (current_user.get("username") or "").strip().lower()

    mb = None
    try:
        from database.mongo_engine import get_mongo_engine
        mongo = get_mongo_engine()
        if mongo and mongo.db is not None:
            doc = mongo.db.mailboxes.find_one({"$or": [{"id": mailbox_id}, {"mailbox_id": mailbox_id}]})
            if doc:
                mb = dict(doc)
    except Exception:
        pass

    if not mb:
        with db.get_connection() as conn:
            row = conn.execute("SELECT * FROM mailbox_rotator WHERE id = ?", (mailbox_id,)).fetchone()
            if row:
                mb = dict(row)

    if not mb:
        raise HTTPException(status_code=404, detail="Mailbox not found.")

    ex_owner = (mb.get("owner_username") or "").strip().lower()
    ex_op = (mb.get("operator_id") or "").strip()
    ex_tenant = (mb.get("tenant_id") or ex_op).strip()
    is_owner = bool(
        is_admin or ex_op == op_id or ex_owner == owner_u or ex_tenant == tenant_id
        or ex_op == tenant_id or ex_tenant == op_id
    )
    if not is_owner:
        raise HTTPException(status_code=403, detail="Forbidden: You can only test your own mailboxes.")

    email_addr = (mb.get("email_address") or "").strip()
    provider_val = (mb.get("provider") or "").strip().lower()
    webhook_url = (mb.get("webhook_url") or "").strip()
    imap_host = (mb.get("imap_host") or "").strip()
    imap_port = int(mb.get("imap_port") or 993)
    imap_user = (mb.get("imap_username") or mb.get("smtp_username") or email_addr).strip()
    imap_pwd = re.sub(r'\s+', '', mb.get("imap_password") or mb.get("smtp_password") or "")
    smtp_host = (mb.get("smtp_host") or "").strip()
    smtp_port = int(mb.get("smtp_port") or 587)
    smtp_user = (mb.get("smtp_username") or email_addr).strip()
    smtp_pwd = re.sub(r'\s+', '', mb.get("smtp_password") or "")

    from core.outreach.inbox_rotator import (
        build_imap_transport_candidates,
        build_smtp_transport_candidates,
        classify_mail_error,
        compute_mailbox_health,
        prioritize_reachable_endpoints,
        resolve_provider_defaults,
    )
    prov_defs = resolve_provider_defaults(email_addr, provider=provider_val, smtp_host=smtp_host, smtp_port=smtp_port, imap_host=imap_host, imap_port=imap_port)
    eff_prov = prov_defs["provider"]
    imap_host = prov_defs["imap_host"]
    imap_port = prov_defs["imap_port"]
    smtp_host = prov_defs["smtp_host"]
    smtp_port = prov_defs["smtp_port"]

    dns_health: Dict[str, Any] = {}
    try:
        from core.outreach.mx_verifier import check_sender_dns_health
        dns_health = check_sender_dns_health(email_addr)
    except Exception:
        pass

    now_iso = datetime.now(timezone.utc).isoformat()

    def _probe_https_bridge_url(url_val: str) -> Dict[str, Any]:
        import urllib.error as _uerr
        try:
            r_probe = urllib.request.Request(url_val, method="GET")
            with urllib.request.urlopen(r_probe, timeout=8) as r_ok:
                ok_flag = 200 <= getattr(r_ok, "status", 200) < 400
                return {"configured": True, "ok": ok_flag, "detail": f"HTTPS 443 endpoint reachable (HTTP {getattr(r_ok, 'status', 200)})"}
        except _uerr.HTTPError as he:
            # Power Automate / Make HTTP triggers frequently return 405 Method Not Allowed on GET while POST (443) is live
            if he.code in (405,):
                return {"configured": True, "ok": True, "detail": f"HTTPS 443 endpoint reachable (HTTP {he.code} POST-ready)"}
            return {"configured": True, "ok": False, "detail": f"HTTP {he.code}: {he.reason}"}
        except Exception as we:
            return {"configured": True, "ok": False, "detail": f"{type(we).__name__}: {str(we)}"}

    # Microsoft 365 with per-user HTTPS Bridge / Webhook URL -> validate HTTPS Port 443 cleanly without SMTP 465/587 or Basic Auth IMAP
    if eff_prov == "microsoft365" and webhook_url:
        wh_bridge_res = _probe_https_bridge_url(webhook_url)
        wh_host = ""
        try:
            import urllib.parse as _up_wh
            wh_host = (_up_wh.urlparse(webhook_url).netloc or "").split(":")[0] or "webhook.https"
        except Exception:
            wh_host = "webhook.https"
        ok_wh = bool(wh_bridge_res["ok"])
        err_wh = "" if ok_wh else f"Webhook: {wh_bridge_res['detail']}"
        imap_bridge = {"ok": ok_wh, "host": "inbound-reply-webhook", "port": 443, "security": "https", "detail": "Inbound Reply Webhook active (HTTPS 443)" if ok_wh else err_wh, "error_category": "" if ok_wh else "WEBHOOK_UNREACHABLE"}
        smtp_bridge = {"ok": ok_wh, "host": wh_host, "port": 443, "security": "https", "detail": wh_bridge_res["detail"], "error_category": "" if ok_wh else "WEBHOOK_UNREACHABLE"}
        health_snapshot = compute_mailbox_health({
            "provider": "microsoft365",
            "webhook_url": webhook_url,
            "webhook_ok": ok_wh,
            "smtp_ok": ok_wh,
            "imap_ok": ok_wh,
            "dns_health": dns_health,
            "last_tested_at": now_iso,
            "last_test_error": err_wh,
        })
        try:
            _mx_p = get_mongo_engine()
            if _mx_p and _mx_p.db is not None:
                _mx_p.db.mailboxes.update_one(
                    {"$or": [{"id": mailbox_id}, {"mailbox_id": mailbox_id}]},
                    {"$set": {
                        "smtp_ok": ok_wh,
                        "imap_ok": ok_wh,
                        "webhook_ok": ok_wh,
                        "webhook_url": webhook_url,
                        "transport_mode": "M365_WEBHOOK_443",
                        "dns_health": dns_health,
                        "last_tested_at": now_iso,
                        "last_test_error": err_wh,
                        "health_state": health_snapshot["health_state"],
                        "health_label": health_snapshot["health_label"],
                        "fallback_active": False,
                        "provider": "microsoft365",
                    }},
                )
        except Exception:
            pass
        return {
            "success": ok_wh,
            "mailbox": email_addr,
            "provider": "microsoft365",
            "transport": "M365_WEBHOOK_443",
            "error_category": "" if ok_wh else "WEBHOOK_UNREACHABLE",
            "recommended_relay": "HTTPS_WEBHOOK_443" if ok_wh else "CHECK_WEBHOOK_URL",
            "webhook": wh_bridge_res,
            "imap": imap_bridge,
            "smtp": smtp_bridge,
            "dns_health": dns_health,
            **health_snapshot,
        }

    # Custom SMTP with per-user HTTPS Bridge / Webhook URL -> validate HTTPS Port 443 cleanly without probing blocked 465/587 ports
    if eff_prov == "custom_smtp" and webhook_url:
        wh_bridge_res = _probe_https_bridge_url(webhook_url)
        wh_host = ""
        try:
            import urllib.parse as _up_wh2
            wh_host = (_up_wh_2 := _up_wh2.urlparse(webhook_url)).netloc.split(":")[0] or "webhook.https"
        except Exception:
            wh_host = "webhook.https"
        ok_wh = bool(wh_bridge_res["ok"])
        err_wh = "" if ok_wh else f"Webhook: {wh_bridge_res['detail']}"
        imap_bridge = {"ok": ok_wh, "host": "inbound-reply-webhook", "port": 443, "security": "https", "detail": "Inbound Reply Webhook active (HTTPS 443)" if ok_wh else err_wh, "error_category": "" if ok_wh else "WEBHOOK_UNREACHABLE"}
        smtp_bridge = {"ok": ok_wh, "host": wh_host, "port": 443, "security": "https", "detail": wh_bridge_res["detail"], "error_category": "" if ok_wh else "WEBHOOK_UNREACHABLE"}
        health_snapshot = compute_mailbox_health({
            "provider": "custom_smtp",
            "webhook_url": webhook_url,
            "webhook_ok": ok_wh,
            "smtp_ok": ok_wh,
            "imap_ok": ok_wh,
            "dns_health": dns_health,
            "last_tested_at": now_iso,
            "last_test_error": err_wh,
        })
        try:
            _mx_p2 = get_mongo_engine()
            if _mx_p2 and _mx_p2.db is not None:
                _mx_p2.db.mailboxes.update_one(
                    {"$or": [{"id": mailbox_id}, {"mailbox_id": mailbox_id}]},
                    {"$set": {
                        "smtp_ok": ok_wh,
                        "imap_ok": ok_wh,
                        "webhook_ok": ok_wh,
                        "webhook_url": webhook_url,
                        "transport_mode": "CUSTOM_WEBHOOK_443",
                        "dns_health": dns_health,
                        "last_tested_at": now_iso,
                        "last_test_error": err_wh,
                        "health_state": health_snapshot["health_state"],
                        "health_label": health_snapshot["health_label"],
                        "fallback_active": False,
                        "provider": "custom_smtp",
                    }},
                )
        except Exception:
            pass
        return {
            "success": ok_wh,
            "mailbox": email_addr,
            "provider": "custom_smtp",
            "transport": "CUSTOM_WEBHOOK_443",
            "error_category": "" if ok_wh else "WEBHOOK_UNREACHABLE",
            "recommended_relay": "HTTPS_WEBHOOK_443" if ok_wh else "CHECK_WEBHOOK_URL",
            "webhook": wh_bridge_res,
            "imap": imap_bridge,
            "smtp": smtp_bridge,
            "dns_health": dns_health,
            **health_snapshot,
        }

    # Microsoft 365 (Graph/OAuth): HTTPS Port 443 Graph/EWS first + automatic Outlook SMTP (587) / IMAP (993) fallback
    if eff_prov == "microsoft365":
        from core.outreach.m365_graph import test_m365_https_connection
        m365_t = test_m365_https_connection(mb)
        ok_m365_https = bool(m365_t.get("ok"))
        m365_transport = m365_t.get("transport", "M365_GRAPH_443")
        is_graph = m365_transport == "M365_GRAPH_443"
        webhook_res = {"configured": False, "ok": False, "detail": "Not used (Microsoft 365 uses HTTPS Port 443 Graph/EWS or Outlook SMTP/IMAP)"}

        imap_res = {
            "ok": ok_m365_https,
            "host": m365_t.get("host", "graph.microsoft.com"),
            "port": 443,
            "detail": m365_t.get("detail", ""),
            "error_category": m365_t.get("error_category", ""),
        }
        smtp_res = {
            "ok": ok_m365_https,
            "host": m365_t.get("host", "graph.microsoft.com"),
            "port": 443,
            "detail": m365_t.get("detail", ""),
            "error_category": m365_t.get("error_category", ""),
        }

        if not ok_m365_https and smtp_user and smtp_pwd:
            # Probe Outlook IMAP 993 SSL and Outlook SMTP 587 STARTTLS cleanly
            m365_imap_err = None
            for m_ih, m_ip, _ in build_imap_transport_candidates(email_addr, provider="microsoft365")[:2]:
                try:
                    mi = imaplib.IMAP4_SSL(m_ih, m_ip, timeout=3.5)
                    mi.login(imap_user, imap_pwd)
                    mi.logout()
                    imap_res = {"ok": True, "host": m_ih, "port": m_ip, "security": "ssl", "detail": f"Authenticated {m_ih}:{m_ip} (SSL)"}
                    break
                except Exception as ie:
                    m365_imap_err = ie
                    if not isinstance(ie, (TimeoutError, ConnectionRefusedError, OSError)):
                        break
            if not imap_res["ok"] and m365_imap_err is not None:
                ic, im = classify_mail_error(m365_imap_err, "outlook.office365.com", 993)
                imap_res = {"ok": False, "host": "outlook.office365.com", "port": 993, "detail": im, "error_category": ic or m365_t.get("error_category", "")}

            m365_smtp_err = None
            last_ms_h, last_ms_p = "smtp-mail.outlook.com", 587
            for m_sh, m_sp, m_sec in build_smtp_transport_candidates(email_addr, provider="microsoft365")[:3]:
                last_ms_h, last_ms_p = m_sh, m_sp
                ms = None
                try:
                    if m_sec == "ssl" or m_sp == 465:
                        ms = smtplib.SMTP_SSL(m_sh, m_sp, timeout=3.0)
                        ms.ehlo()
                    else:
                        ms = smtplib.SMTP(m_sh, m_sp, timeout=3.0)
                        ms.ehlo()
                        ms.starttls()
                        ms.ehlo()
                    ms.login(smtp_user, smtp_pwd)
                    ms.quit()
                    smtp_res = {"ok": True, "host": m_sh, "port": m_sp, "security": m_sec, "detail": f"Authenticated {m_sh}:{m_sp} ({m_sec.upper()})"}
                    break
                except Exception as se:
                    m365_smtp_err = se
                    try:
                        if ms:
                            ms.close()
                    except Exception:
                        pass
                    if not isinstance(se, (TimeoutError, ConnectionRefusedError, OSError, smtplib.SMTPConnectError, smtplib.SMTPServerDisconnected)):
                        break
            if not smtp_res["ok"] and m365_smtp_err is not None:
                sc, sm = classify_mail_error(m365_smtp_err, last_ms_h, last_ms_p)
                smtp_res = {"ok": False, "host": last_ms_h, "port": last_ms_p, "detail": sm, "error_category": sc or m365_t.get("error_category", "")}

        ok_m365 = bool(ok_m365_https or (smtp_res["ok"] and imap_res["ok"]))
        eff_transport = m365_transport if ok_m365_https else ("OUTLOOK_SMTP_IMAP" if ok_m365 else m365_transport)
        err_parts = []
        if not smtp_res["ok"]:
            err_parts.append(f"SMTP/443: {smtp_res['detail']}")
        if not imap_res["ok"] and imap_res["detail"] != smtp_res["detail"]:
            err_parts.append(f"IMAP/443: {imap_res['detail']}")
        err_summary = "" if ok_m365 else " | ".join(err_parts or [m365_t.get("detail", "Microsoft 365 authentication failed")])
        health_snapshot = compute_mailbox_health({
            "provider": "microsoft365",
            "webhook_url": "",
            "graph_ok": bool(ok_m365_https and is_graph),
            "ews_ok": bool(ok_m365_https and not is_graph),
            "smtp_ok": bool(smtp_res["ok"]),
            "imap_ok": bool(imap_res["ok"]),
            "has_oauth_token": bool(mb.get("oauth_access_token") or mb.get("oauth_refresh_token")),
            "dns_health": dns_health,
            "last_tested_at": now_iso,
            "last_test_error": err_summary,
        })
        try:
            _mx_persist = get_mongo_engine()
            if _mx_persist and _mx_persist.db is not None:
                _mx_persist.db.mailboxes.update_one(
                    {"$or": [{"id": mailbox_id}, {"mailbox_id": mailbox_id}]},
                    {"$set": {
                        "smtp_ok": bool(smtp_res["ok"]),
                        "imap_ok": bool(imap_res["ok"]),
                        "graph_ok": bool(ok_m365_https and is_graph),
                        "ews_ok": bool(ok_m365_https and not is_graph),
                        "webhook_url": "",
                        "webhook_ok": None,
                        "smtp_host": smtp_res.get("host") or "graph.microsoft.com",
                        "smtp_port": int(smtp_res.get("port") or 443),
                        "imap_host": imap_res.get("host") or "graph.microsoft.com",
                        "imap_port": int(imap_res.get("port") or 443),
                        "transport_mode": eff_transport,
                        "dns_health": dns_health,
                        "last_tested_at": now_iso,
                        "last_test_error": err_summary,
                        "health_state": health_snapshot["health_state"],
                        "health_label": health_snapshot["health_label"],
                        "fallback_active": False,
                        "provider": "microsoft365",
                    }},
                )
        except Exception:
            pass
        eff_err_cat = "" if ok_m365 else (smtp_res.get("error_category") or imap_res.get("error_category") or m365_t.get("error_category", ""))
        return {
            "success": ok_m365,
            "mailbox": email_addr,
            "provider": "microsoft365",
            "transport": eff_transport,
            "error_category": eff_err_cat,
            "recommended_relay": ("HTTPS_GRAPH_443" if ok_m365_https else ("OUTLOOK_SMTP_IMAP" if ok_m365 else (eff_err_cat or "M365_AUTH_OR_FIREWALL_BLOCKED"))),
            "webhook": webhook_res,
            "imap": imap_res,
            "smtp": smtp_res,
            "dns_health": dns_health,
            **health_snapshot,
        }

    webhook_url = webhook_url if eff_prov == "google" else ""
    webhook_res: Dict[str, Any] = {
        "configured": bool(webhook_url),
        "ok": False,
        "detail": "Not configured" if eff_prov == "google" else "Not used (Custom SMTP uses direct auto-port SMTP/IMAP)",
    }
    if webhook_url and eff_prov == "google":
        try:
            req = urllib.request.Request(webhook_url, method="GET")
            with urllib.request.urlopen(req, timeout=8) as r:
                webhook_res = {"configured": True, "ok": 200 <= r.status < 400, "detail": f"HTTP {r.status} reachable"}
        except Exception as we:
            webhook_res = {"configured": True, "ok": False, "detail": f"{type(we).__name__}: {str(we)}"}

    imap_res: Dict[str, Any] = {"ok": False, "detail": "Missing IMAP credentials", "host": imap_host, "port": imap_port, "error_category": ""}
    if imap_user and imap_pwd:
        last_ie = None
        last_ih, last_ip = imap_host, imap_port
        imap_deadline = time.monotonic() + (12.0 if eff_prov == "custom_smtp" else 10.0)
        max_icands = 8 if eff_prov == "custom_smtp" else 4
        imap_cands = build_imap_transport_candidates(email_addr, provider=eff_prov, primary_host=imap_host, primary_port=imap_port, primary_security=mb.get("imap_security", ""))
        if eff_prov == "custom_smtp":
            imap_cands = prioritize_reachable_endpoints(imap_cands, timeout=1.6, max_probe=8)
        for c_host, c_port, c_sec in imap_cands[:max_icands]:
            if time.monotonic() >= imap_deadline:
                last_ie = TimeoutError("IMAP connection test exceeded budget")
                break
            last_ih, last_ip = c_host, c_port
            try:
                if c_sec == "ssl" or c_port == 993:
                    m = imaplib.IMAP4_SSL(c_host, c_port, timeout=4.5)
                else:
                    m = imaplib.IMAP4(c_host, c_port, timeout=4.5)
                    if c_sec == "starttls":
                        m.starttls()
                m.login(imap_user, imap_pwd)
                m.logout()
                imap_res = {"ok": True, "host": c_host, "port": c_port, "security": c_sec, "detail": f"Authenticated {c_host}:{c_port} ({c_sec.upper()})"}
                if (c_host, c_port, c_sec) != (mb.get("imap_host"), mb.get("imap_port"), mb.get("imap_security")):
                    try:
                        with db.get_connection() as uconn:
                            uconn.execute("UPDATE mailbox_rotator SET imap_host = ?, imap_port = ? WHERE id = ?", (c_host, c_port, mailbox_id))
                            uconn.commit()
                        _mx_t = get_mongo_engine()
                        if _mx_t and _mx_t.db is not None:
                            _mx_t.db.mailboxes.update_one(
                                {"$or": [{"id": mailbox_id}, {"mailbox_id": mailbox_id}]},
                                {"$set": {"imap_host": c_host, "imap_port": c_port, "imap_security": c_sec}},
                            )
                    except Exception:
                        pass
                break
            except Exception as ie:
                last_ie = ie
                if not isinstance(ie, (TimeoutError, ConnectionRefusedError, OSError, imaplib.IMAP4.error)):
                    break
        if not imap_res["ok"] and last_ie:
            imap_cat, imap_msg = classify_mail_error(last_ie, last_ih, last_ip) if eff_prov == "custom_smtp" else ("", f"{type(last_ie).__name__}: {str(last_ie)}")
            imap_res = {"ok": False, "host": last_ih, "port": last_ip, "detail": imap_msg, "error_category": imap_cat}

    smtp_res: Dict[str, Any] = {"ok": False, "detail": "Missing SMTP credentials", "host": smtp_host, "port": smtp_port, "error_category": ""}
    if smtp_user and smtp_pwd:
        last_se = None
        last_sh, last_sp = smtp_host, smtp_port
        smtp_deadline = time.monotonic() + (14.0 if eff_prov == "custom_smtp" else 10.0)
        max_scands = 10 if eff_prov == "custom_smtp" else 4
        smtp_cands = build_smtp_transport_candidates(email_addr, provider=eff_prov, primary_host=smtp_host, primary_port=smtp_port, primary_security=mb.get("smtp_security", ""))
        if eff_prov == "custom_smtp":
            smtp_cands = prioritize_reachable_endpoints(smtp_cands, timeout=1.6, max_probe=10)
        for s_host, s_port, s_sec in smtp_cands[:max_scands]:
            if time.monotonic() >= smtp_deadline:
                last_se = TimeoutError("SMTP connection test exceeded budget")
                break
            last_sh, last_sp = s_host, s_port
            s = None
            try:
                if s_sec == "ssl" or s_port == 465:
                    s = smtplib.SMTP_SSL(s_host, s_port, timeout=4.0)
                    s.ehlo()
                else:
                    s = smtplib.SMTP(s_host, s_port, timeout=4.0)
                    s.ehlo()
                    if s_sec != "plain":
                        s.starttls()
                        s.ehlo()
                s.login(smtp_user, smtp_pwd)
                s.quit()
                smtp_res = {"ok": True, "host": s_host, "port": s_port, "security": s_sec, "detail": f"Authenticated {s_host}:{s_port} ({s_sec.upper()})"}
                if (s_host, s_port, s_sec) != (mb.get("smtp_host"), mb.get("smtp_port"), mb.get("smtp_security")):
                    try:
                        with db.get_connection() as uconn:
                            uconn.execute("UPDATE mailbox_rotator SET smtp_host = ?, smtp_port = ? WHERE id = ?", (s_host, s_port, mailbox_id))
                            uconn.commit()
                        _mx_t = get_mongo_engine()
                        if _mx_t and _mx_t.db is not None:
                            _mx_t.db.mailboxes.update_one(
                                {"$or": [{"id": mailbox_id}, {"mailbox_id": mailbox_id}]},
                                {"$set": {"smtp_host": s_host, "smtp_port": s_port, "smtp_security": s_sec}},
                            )
                    except Exception:
                        pass
                break
            except Exception as se:
                last_se = se
                try:
                    if s:
                        s.close()
                except Exception:
                    pass
                if not isinstance(se, (TimeoutError, ConnectionRefusedError, OSError, smtplib.SMTPConnectError, smtplib.SMTPServerDisconnected)) and "starttls" not in str(se).lower() and "ssl" not in str(se).lower():
                    break
        if not smtp_res["ok"] and last_se:
            if eff_prov == "custom_smtp":
                smtp_cat, smtp_msg = classify_mail_error(last_se, last_sh, last_sp)
                smtp_res = {"ok": False, "host": last_sh, "port": last_sp, "detail": smtp_msg, "error_category": smtp_cat}
            else:
                smtp_res = {"ok": False, "host": last_sh, "port": last_sp, "detail": f"{type(last_se).__name__}: {str(last_se)} (Try HTTPS Webhook if port blocked)", "error_category": ""}

    env_relay = bool(
        eff_prov == "google"
        and (
            (os.getenv("GMAIL_WEBHOOK_URL") or "").strip()
            or (os.getenv("OUTBOUND_RELAY_WEBHOOK_URL") or "").strip()
        )
    )
    err_summary = " | ".join(
        part for part in (
            "" if smtp_res["ok"] else f"SMTP: {smtp_res['detail']}",
            "" if imap_res["ok"] else f"IMAP: {imap_res['detail']}",
            "" if (not webhook_url or webhook_res["ok"]) else f"Webhook: {webhook_res['detail']}",
        ) if part
    )
    health_snapshot = compute_mailbox_health({
        "provider": eff_prov,
        "webhook_url": webhook_url,
        "webhook_ok": webhook_res["ok"] if webhook_url else None,
        "smtp_ok": bool(smtp_res["ok"]),
        "imap_ok": bool(imap_res["ok"]),
        "dns_health": dns_health,
        "last_tested_at": now_iso,
        "last_test_error": err_summary,
    })
    try:
        _mx_persist = get_mongo_engine()
        if _mx_persist and _mx_persist.db is not None:
            _mx_persist.db.mailboxes.update_one(
                {"$or": [{"id": mailbox_id}, {"mailbox_id": mailbox_id}]},
                {"$set": {
                    "smtp_ok": bool(smtp_res["ok"]),
                    "imap_ok": bool(imap_res["ok"]),
                    "webhook_ok": webhook_res["ok"] if webhook_url else None,
                    "webhook_url": webhook_url,
                    "dns_health": dns_health,
                    "last_tested_at": now_iso,
                    "last_test_error": err_summary,
                    "health_state": health_snapshot["health_state"],
                    "health_label": health_snapshot["health_label"],
                    "fallback_active": health_snapshot["fallback_active"],
                    "provider": eff_prov,
                }},
            )
    except Exception:
        pass

    if eff_prov == "custom_smtp":
        rec_rel = "SMTP" if smtp_res["ok"] else (smtp_res.get("error_category") or imap_res.get("error_category") or "CHECK_PORT_OR_CREDENTIALS")
    else:
        rec_rel = "WEBHOOK" if webhook_res["ok"] else ("SMTP" if smtp_res["ok"] else ("ENV_RELAY_FALLBACK" if env_relay else "CONFIGURE_WEBHOOK"))

    return {
        "success": bool(imap_res["ok"] and ((eff_prov == "google" and webhook_res["ok"]) or smtp_res["ok"])),
        "mailbox": email_addr,
        "provider": eff_prov,
        "error_category": smtp_res.get("error_category") or imap_res.get("error_category") or "",
        "recommended_relay": rec_rel,
        "webhook": webhook_res,
        "imap": imap_res,
        "smtp": smtp_res,
        "dns_health": dns_health,
        **health_snapshot,
    }


@router.delete("/mailboxes/{mailbox_id}")
def delete_mailbox(mailbox_id: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """Deletes an enrolled mailbox."""
    db = get_db_engine()
    is_admin = current_user.get("role") == "admin"
    tenant_id = current_user.get("tenant_id") or current_user.get("id")
    op_id = current_user["id"]
    owner_u = (current_user.get("username") or "").strip().lower()

    existing = None
    with db.get_connection() as conn:
        row = conn.execute("SELECT id, operator_id, owner_username, email_address, COALESCE(tenant_id, operator_id) as tenant_id, COALESCE(provider, '') as provider FROM mailbox_rotator WHERE id = ?", (mailbox_id,)).fetchone()
        if row:
            existing = dict(row)
        else:
            # Check MongoDB Atlas if missing from SQLite
            try:
                from database.mongo_engine import get_mongo_engine
                mongo = get_mongo_engine()
                if mongo and mongo.db is not None:
                    doc = mongo.db.mailboxes.find_one({"$or": [{"id": mailbox_id}, {"mailbox_id": mailbox_id}]})
                    if doc:
                        existing = {
                            "id": doc.get("id") or doc.get("mailbox_id"),
                            "operator_id": doc.get("operator_id", ""),
                            "owner_username": doc.get("owner_username", ""),
                            "email_address": doc.get("email_address", ""),
                            "provider": doc.get("provider", ""),
                            "tenant_id": doc.get("tenant_id") or doc.get("operator_id", "")
                        }
            except Exception:
                pass

        if not existing:
            raise HTTPException(status_code=404, detail="Mailbox not found.")

        ex_owner = (existing["owner_username"] or "").strip().lower()
        ex_op = (existing["operator_id"] or "").strip()
        ex_tenant = (existing["tenant_id"] or ex_op).strip()

        is_owner = bool(
            is_admin or
            ex_op == op_id or
            ex_owner == owner_u or
            ex_tenant == tenant_id or
            ex_op == tenant_id or
            ex_tenant == op_id
        )
        if not is_owner:
            raise HTTPException(status_code=403, detail="Forbidden: You can only delete your own mailboxes.")

        conn.execute("DELETE FROM mailbox_rotator WHERE id = ? OR lower(email_address) = ?", (mailbox_id, str(existing.get("email_address", "")).lower()))
        conn.commit()

    try:
        from database.mongo_engine import get_mongo_engine
        import re
        from bson import ObjectId
        mongo = get_mongo_engine()
        if mongo and mongo.db is not None:
            del_or = [
                {"id": mailbox_id},
                {"mailbox_id": mailbox_id},
                {"_id": mailbox_id}
            ]
            if existing and existing.get("id"):
                del_or.append({"id": existing["id"]})
                del_or.append({"mailbox_id": existing["id"]})
            if existing and existing.get("email_address"):
                em = str(existing["email_address"]).strip().lower()
                del_or.append({"email_address": em})
                try:
                    del_or.append({"email_address": {"$regex": f"^{re.escape(em)}$", "$options": "i"}})
                except Exception:
                    pass
            try:
                if ObjectId.is_valid(mailbox_id):
                    del_or.append({"_id": ObjectId(mailbox_id)})
                if existing and existing.get("id") and ObjectId.is_valid(str(existing["id"])):
                    del_or.append({"_id": ObjectId(str(existing["id"]))})
            except Exception:
                pass
            mongo.db["mailboxes"].delete_many({"$or": del_or})
    except Exception:
        pass

    return {"success": True, "deleted_id": mailbox_id, "email": existing.get("email_address", "")}


def _build_external_base_url(request: Request) -> str:
    """Resolves external https:// base URL cleanly behind Render/Railway reverse proxies."""
    fwd_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    fwd_host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip()
    if fwd_host:
        is_local = fwd_host.startswith(("localhost", "127.0.0.1"))
        scheme = "http" if is_local else (fwd_proto if fwd_proto in ("https", "http") and fwd_proto == "https" else "https")
        return f"{scheme}://{fwd_host}".rstrip("/")
    raw_base = str(request.base_url).rstrip("/")
    if raw_base.startswith("http://") and not raw_base.startswith(("http://localhost", "http://127.0.0.1")):
        raw_base = "https://" + raw_base[len("http://"):]
    return raw_base


def _persist_m365_connected_tokens(mongo, mb_id: str, tok_res: Dict[str, Any]) -> Dict[str, Any]:
    now_iso = datetime.now(timezone.utc).isoformat()
    updates = {
        "oauth_access_token": tok_res["oauth_access_token"],
        "oauth_refresh_token": tok_res.get("oauth_refresh_token", ""),
        "oauth_expires_at": tok_res["oauth_expires_at"],
        "m365_auth_mode": "GRAPH_OAUTH",
        "provider": "microsoft365",
        "webhook_url": "",
        "transport_mode": "M365_GRAPH_443",
        "smtp_host": "graph.microsoft.com",
        "smtp_port": 443,
        "imap_host": "graph.microsoft.com",
        "imap_port": 443,
        "graph_ok": True,
        "smtp_ok": True,
        "imap_ok": True,
        "health_state": "HEALTHY",
        "health_label": "GRAPH 443 READY",
        "fallback_active": False,
        "last_tested_at": now_iso,
        "last_test_error": "",
        "updated_at": now_iso,
    }
    if tok_res.get("oauth_tenant_id"):
        updates["oauth_tenant_id"] = tok_res["oauth_tenant_id"]
    if tok_res.get("oauth_client_id"):
        updates["oauth_client_id"] = tok_res["oauth_client_id"]
    mongo.db.mailboxes.update_one({"$or": [{"id": mb_id}, {"mailbox_id": mb_id}]}, {"$set": updates})
    return updates


@router.get("/mailboxes/m365/oauth/start/{mailbox_id}")
def start_m365_oauth(
    mailbox_id: str,
    request: Request,
    client_id: Optional[str] = Query(None),
    tenant_id: Optional[str] = Query(None),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Generates a Microsoft Identity OAuth 2.0 consent URL (HTTPS 443) and stores signed state in MongoDB."""
    from core.outreach.m365_graph import build_m365_oauth_authorize_url, resolve_m365_tenant
    from database.mongo_engine import get_mongo_engine
    mongo = get_mongo_engine()
    if mongo is None or mongo.db is None:
        raise HTTPException(status_code=503, detail="MongoDB is required for M365 OAuth authorization.")
    doc = mongo.db.mailboxes.find_one({"$or": [{"id": mailbox_id}, {"mailbox_id": mailbox_id}]})
    if not doc:
        raise HTTPException(status_code=404, detail="Mailbox not found in MongoDB.")
    is_admin = current_user.get("role") == "admin"
    op_id = current_user["id"]
    owner_u = (current_user.get("username") or "").strip().lower()
    req_tenant = current_user.get("tenant_id") or op_id
    ex_owner = (doc.get("owner_username") or "").strip().lower()
    ex_op = (doc.get("operator_id") or "").strip()
    ex_tenant = (doc.get("tenant_id") or ex_op).strip()
    if not (is_admin or ex_op == op_id or ex_owner == owner_u or ex_tenant == req_tenant):
        raise HTTPException(status_code=403, detail="Forbidden: You can only authorize your own mailboxes.")

    state = str(uuid.uuid4())
    base_url = _build_external_base_url(request)
    redirect_uri = f"{base_url}/api/mailboxes/m365/oauth/callback"
    eff_tenant = (tenant_id or "").strip() or resolve_m365_tenant(doc, doc.get("email_address") or "")
    eff_client = (client_id or "").strip() or (doc.get("oauth_client_id") or "").strip() or os.getenv("M365_CLIENT_ID", "").strip()
    mongo.db["m365_oauth_states"].update_one(
        {"state": state},
        {"$set": {
            "state": state,
            "mailbox_id": doc.get("id") or doc.get("mailbox_id") or mailbox_id,
            "redirect_uri": redirect_uri,
            "oauth_tenant_id": eff_tenant,
            "oauth_client_id": eff_client,
            "oauth_client_secret": (doc.get("oauth_client_secret") or "").strip(),
            "created_at": datetime.now(timezone.utc).isoformat(),
        }},
        upsert=True,
    )
    auth_url = build_m365_oauth_authorize_url(
        redirect_uri=redirect_uri,
        state=state,
        login_hint=doc.get("email_address") or "",
        tenant_id=eff_tenant,
        client_id=eff_client,
    )
    if not auth_url:
        raise HTTPException(
            status_code=400,
            detail="Microsoft Graph OAuth requires M365_CLIENT_ID in server environment variables. Using Email + Password (EWS HTTPS 443 / Outlook SMTP & IMAP).",
        )
    return {
        "success": True,
        "authorize_url": auth_url,
        "redirect_uri": redirect_uri,
        "tenant_id": eff_tenant,
        "uses_custom_app": bool(eff_client),
        "state": state,
    }


@router.get("/mailboxes/m365/oauth/callback")
def complete_m365_oauth(code: str = "", state: str = "", error: str = "", error_description: str = ""):
    """Completes Microsoft 365 OAuth 2.0 HTTPS 443 authorization and persists Graph tokens in MongoDB."""
    from core.outreach.m365_graph import exchange_m365_oauth_code
    from database.mongo_engine import get_mongo_engine
    if error:
        safe_err = (error_description or error)[:300]
        return HTMLResponse(f"<html><body style='font-family:monospace;padding:24px;'><h3>Microsoft 365 Authorization Failed</h3><p>{safe_err}</p></body></html>", status_code=400)
    if not code or not state:
        return HTMLResponse("<html><body style='font-family:monospace;padding:24px;'><h3>Missing OAuth code or state.</h3></body></html>", status_code=400)
    mongo = get_mongo_engine()
    if mongo is None or mongo.db is None:
        return HTMLResponse("<html><body>MongoDB unavailable.</body></html>", status_code=503)
    st_doc = mongo.db["m365_oauth_states"].find_one({"state": state})
    if not st_doc:
        return HTMLResponse("<html><body style='font-family:monospace;padding:24px;'><h3>Invalid or expired OAuth state.</h3></body></html>", status_code=400)
    mongo.db["m365_oauth_states"].delete_one({"state": state})

    mb_id = st_doc["mailbox_id"]
    tok_res = exchange_m365_oauth_code(
        code=code,
        redirect_uri=st_doc["redirect_uri"],
        tenant_id=st_doc.get("oauth_tenant_id") or "common",
        client_id=st_doc.get("oauth_client_id") or "",
        client_secret=st_doc.get("oauth_client_secret") or "",
    )
    if not tok_res.get("ok"):
        return HTMLResponse(f"<html><body style='font-family:monospace;padding:24px;'><h3>Microsoft 365 Token Exchange Failed</h3><p>{tok_res.get('detail')}</p></body></html>", status_code=400)

    _persist_m365_connected_tokens(mongo, mb_id, tok_res)
    return HTMLResponse(
        f"""<html><body style="font-family:monospace;background:#0b1120;color:#e2e8f0;padding:28px;">
        <h3 style="color:#22c55e;">Microsoft 365 Connected Over HTTPS (Port 443)</h3>
        <p>OAuth Graph tokens saved to MongoDB. You can close this window and return to Nexus-Pulse.</p>
        <script>try{{if(window.opener){{window.opener.postMessage({{type:"m365_oauth_connected",mailbox_id:{json.dumps(mb_id)}}},"*");}}setTimeout(function(){{window.close();}},1200);}}catch(e){{}}</script>
        </body></html>"""
    )


@router.post("/mailboxes/m365/device-code/start/{mailbox_id}")
def start_m365_device_login(mailbox_id: str, payload: Optional[Dict[str, Any]] = None, current_user: Dict[str, Any] = Depends(get_current_user)):
    """Starts Microsoft OAuth 2.0 Device Code flow (no redirect URI registration required) persisted in MongoDB."""
    from core.outreach.m365_graph import start_m365_device_code
    from database.mongo_engine import get_mongo_engine
    mongo = get_mongo_engine()
    if mongo is None or mongo.db is None:
        raise HTTPException(status_code=503, detail="MongoDB is required for M365 Device Code authorization.")
    doc = mongo.db.mailboxes.find_one({"$or": [{"id": mailbox_id}, {"mailbox_id": mailbox_id}]})
    if not doc:
        raise HTTPException(status_code=404, detail="Mailbox not found in MongoDB.")
    is_admin = current_user.get("role") == "admin"
    op_id = current_user["id"]
    owner_u = (current_user.get("username") or "").strip().lower()
    req_tenant = current_user.get("tenant_id") or op_id
    ex_owner = (doc.get("owner_username") or "").strip().lower()
    ex_op = (doc.get("operator_id") or "").strip()
    ex_tenant = (doc.get("tenant_id") or ex_op).strip()
    if not (is_admin or ex_op == op_id or ex_owner == owner_u or ex_tenant == req_tenant):
        raise HTTPException(status_code=403, detail="Forbidden: You can only authorize your own mailboxes.")

    body_d = payload if isinstance(payload, dict) else {}
    res = start_m365_device_code(
        doc,
        tenant_id=str(body_d.get("oauth_tenant_id") or "").strip(),
        client_id=str(body_d.get("oauth_client_id") or "").strip(),
    )
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("detail") or "Failed to initiate Microsoft Device Code flow.")

    flow_id = str(uuid.uuid4())
    mongo.db["m365_oauth_states"].update_one(
        {"flow_id": flow_id},
        {"$set": {
            "flow_id": flow_id,
            "mailbox_id": doc.get("id") or doc.get("mailbox_id") or mailbox_id,
            "device_code": res["device_code"],
            "user_code": res["user_code"],
            "verification_uri": res["verification_uri"],
            "oauth_tenant_id": res["tenant_id"],
            "oauth_client_id": res["client_id"],
            "oauth_client_secret": (doc.get("oauth_client_secret") or "").strip(),
            "created_at": datetime.now(timezone.utc).isoformat(),
        }},
        upsert=True,
    )
    return {
        "success": True,
        "flow_id": flow_id,
        "user_code": res["user_code"],
        "verification_uri": res["verification_uri"],
        "expires_in": res["expires_in"],
        "interval": res["interval"],
        "tenant_id": res["tenant_id"],
        "message": res["message"],
    }


@router.post("/mailboxes/m365/device-code/poll/{mailbox_id}")
def poll_m365_device_login(mailbox_id: str, payload: Optional[Dict[str, Any]] = None, current_user: Dict[str, Any] = Depends(get_current_user)):
    """Polls Microsoft Device Code flow and persists Graph OAuth tokens to MongoDB upon user completion."""
    from core.outreach.m365_graph import poll_m365_device_code
    from database.mongo_engine import get_mongo_engine
    mongo = get_mongo_engine()
    if mongo is None or mongo.db is None:
        raise HTTPException(status_code=503, detail="MongoDB is required for M365 Device Code polling.")
    doc = mongo.db.mailboxes.find_one({"$or": [{"id": mailbox_id}, {"mailbox_id": mailbox_id}]})
    if not doc:
        raise HTTPException(status_code=404, detail="Mailbox not found in MongoDB.")
    is_admin = current_user.get("role") == "admin"
    op_id = current_user["id"]
    owner_u = (current_user.get("username") or "").strip().lower()
    req_tenant = current_user.get("tenant_id") or op_id
    ex_owner = (doc.get("owner_username") or "").strip().lower()
    ex_op = (doc.get("operator_id") or "").strip()
    ex_tenant = (doc.get("tenant_id") or ex_op).strip()
    if not (is_admin or ex_op == op_id or ex_owner == owner_u or ex_tenant == req_tenant):
        raise HTTPException(status_code=403, detail="Forbidden: You can only authorize your own mailboxes.")

    body_d = payload if isinstance(payload, dict) else {}
    flow_id = str(body_d.get("flow_id") or "").strip()
    st_q: Dict[str, Any] = {"flow_id": flow_id} if flow_id else {"mailbox_id": doc.get("id") or mailbox_id, "device_code": {"$exists": True}}
    st_doc = mongo.db["m365_oauth_states"].find_one(st_q)
    if not st_doc or not st_doc.get("device_code"):
        raise HTTPException(status_code=404, detail="No active Device Code session found. Start a new login code.")

    poll_res = poll_m365_device_code(
        device_code=st_doc["device_code"],
        mb=doc,
        tenant_id=st_doc.get("oauth_tenant_id") or "",
        client_id=st_doc.get("oauth_client_id") or "",
        client_secret=st_doc.get("oauth_client_secret") or "",
    )
    if poll_res.get("ok"):
        mb_target = st_doc.get("mailbox_id") or doc.get("id") or mailbox_id
        mongo.db["m365_oauth_states"].delete_many({"$or": [{"flow_id": st_doc.get("flow_id")}, {"mailbox_id": mb_target}]})
        _persist_m365_connected_tokens(mongo, mb_target, poll_res)
        return {
            "success": True,
            "status": "CONNECTED",
            "detail": f"Microsoft 365 ({doc.get('email_address')}) authorized via HTTPS Port 443!",
        }

    st_name = poll_res.get("status", "ERROR")
    if st_name in ("EXPIRED", "DENIED", "ERROR"):
        mongo.db["m365_oauth_states"].delete_many({"flow_id": st_doc.get("flow_id")})
    return {
        "success": False,
        "status": st_name,
        "detail": poll_res.get("detail") or "Waiting for authorization...",
    }


# -------------------------------------------------------------
# 10. HOT LEADS, REPLIES & IMAP BOUNCE LISTENER
# -------------------------------------------------------------
@router.get("/outreach/hot-leads")
def get_hot_leads(
    workspace_mode: Optional[str] = Query(None),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Returns detected Hot Leads strictly scoped for this user & optional workspace_mode."""
    listener = get_reply_listener()
    target_op = current_user["id"]
    owner_u = (current_user.get("username") or "").strip().lower()
    is_admin = current_user.get("role") == "admin"
    items = listener.get_hot_lead_alerts(
        operator_id=target_op,
        owner_username=owner_u,
        is_admin=is_admin,
        workspace_mode=workspace_mode,
    )
    for it in items:
        if isinstance(it, dict) and it.get("company_name"):
            it["company_name"] = re.sub(
                r'^(?:contact\s+us\s*[:\-–—]?\s*|contact\s+)',
                '',
                str(it["company_name"]).strip(),
                flags=re.IGNORECASE,
            ).strip() or it["company_name"]
    return items


@router.delete("/outreach/replies/{reply_id}")
@router.delete("/outreach/hot-leads/{reply_id}")
def delete_hot_lead_reply(reply_id: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """Deletes a reply/hot-lead card strictly within user scope and cleans up orphan lead references."""
    tenant_id = (current_user.get("tenant_id") or current_user.get("id") or "").strip()
    op_id = (current_user.get("id") or "").strip()
    owner_u = (current_user.get("username") or "").strip().lower()
    is_admin = current_user.get("role") == "admin"

    deleted_reply = None
    try:
        mongo = get_mongo_engine()
        if mongo and mongo.db is not None:
            q: Dict[str, Any] = {"id": reply_id}
            if not is_admin:
                tf = mongo._build_tenant_filter(owner_username=owner_u, operator_id=op_id, tenant_id=tenant_id)
                if tf:
                    q = {"$and": [q, tf]}
            doc = mongo.db.inbox_replies.find_one(q)
            if doc:
                deleted_reply = dict(doc)
                deleted_reply.pop("_id", None)
                mongo.db.inbox_replies.delete_many({"id": reply_id})
                qid = (deleted_reply.get("queue_id") or "").strip()
                lid = (deleted_reply.get("lead_id") or "").strip()
                if qid:
                    mongo.db.outreach.update_many(
                        {"$or": [{"id": qid}, {"queue_id": qid}], "status": "HOT_LEAD"},
                        {"$set": {"status": "SENT", "is_hot_lead": 0}},
                    )
                if lid and mongo.db.outreach.count_documents({"lead_id": lid}) == 0:
                    mongo.db.leads.delete_many({"$or": [{"lead_id": lid}, {"id": lid}]})
    except Exception as ex:
        logger.warning(f"[DELETE REPLY] Mongo error: {ex}")

    with get_db_engine().get_connection() as conn:
        row = conn.execute("SELECT id, lead_id, operator_id, owner_username, tenant_id FROM inbox_replies WHERE id = ?", (reply_id,)).fetchone()
        if row:
            rd = dict(row)
            if not is_admin:
                r_op = (rd.get("operator_id") or "").strip()
                r_own = (rd.get("owner_username") or "").strip().lower()
                r_tid = (rd.get("tenant_id") or "").strip()
                if op_id not in (r_op, r_tid) and owner_u != r_own and tenant_id not in (r_op, r_tid):
                    raise HTTPException(status_code=403, detail="Unauthorized to delete this reply.")
            if not deleted_reply:
                deleted_reply = rd
            conn.execute("DELETE FROM inbox_replies WHERE id = ?", (reply_id,))
            lid_sq = (rd.get("lead_id") or "").strip()
            if lid_sq:
                try:
                    conn.execute("UPDATE outreach_queue SET status = 'SENT' WHERE lead_id = ? AND status = 'HOT_LEAD'", (lid_sq,))
                except Exception:
                    pass
            conn.commit()

    if not deleted_reply:
        raise HTTPException(status_code=404, detail=f"Reply '{reply_id}' not found.")

    return {"success": True, "deleted_id": reply_id, "lead_id": deleted_reply.get("lead_id")}


@router.post("/outreach/send-hot-reply")
def send_hot_reply(req: DispatchHotReplyRequest, current_user: Dict[str, Any] = Depends(get_current_user)):
    """Dispatches a live response to a Hot Lead inquiry via webhook/SMTP and transitions lead cleanly to Converted (CLOSED)."""
    import smtplib
    from email.mime.text import MIMEText
    from email.utils import formataddr, formatdate, make_msgid

    db = get_db_engine()
    rotator = get_inbox_rotator()
    target_op = current_user["id"]
    owner_u = (current_user.get("username") or "").strip().lower()
    tenant_id = (current_user.get("tenant_id") or target_op or "").strip()

    # Resolve original reply / outreach record first so Hot Reply uses the exact originating mailbox & workspace_mode
    orig_subj = None
    orig_msg_id = None
    _rep_lead_id = None
    _rep_sender_email = (req.recipient or "").strip().lower()
    _rep_queue_id = None
    _orig_mailbox_used = None
    _orig_workspace_mode = None

    with db.get_connection() as conn:
        rep_row = conn.execute(
            "SELECT id, lead_id, sender_email, subject, message_id FROM inbox_replies WHERE id = ? OR lead_id = ? ORDER BY received_at DESC LIMIT 1",
            (req.reply_id, req.reply_id)
        ).fetchone()
        if not rep_row and _rep_sender_email:
            rep_row = conn.execute(
                "SELECT id, lead_id, sender_email, subject, message_id FROM inbox_replies WHERE lower(sender_email) = ? AND (lower(owner_username) = ? OR operator_id = ?) ORDER BY received_at DESC LIMIT 1",
                (_rep_sender_email, owner_u, target_op)
            ).fetchone()
        if rep_row:
            orig_subj = rep_row["subject"]
            orig_msg_id = rep_row["message_id"]
            _rep_lead_id = rep_row["lead_id"] or _rep_lead_id
            _rep_sender_email = (rep_row["sender_email"] or _rep_sender_email).strip().lower()
        q_row = conn.execute(
            "SELECT id, lead_id, recipient, subject, message_id, mailbox_used, COALESCE(workspace_mode, 'google') as workspace_mode FROM outreach_queue WHERE id = ? OR lead_id = ? LIMIT 1",
            (req.reply_id, _rep_lead_id or req.reply_id)
        ).fetchone()
        if q_row:
            _rep_queue_id = q_row["id"]
            _rep_lead_id = _rep_lead_id or q_row["lead_id"]
            _rep_sender_email = _rep_sender_email or (q_row["recipient"] or "").strip().lower()
            orig_subj = orig_subj or q_row["subject"]
            orig_msg_id = orig_msg_id or q_row["message_id"]
            _orig_mailbox_used = _orig_mailbox_used or q_row["mailbox_used"]
            _orig_workspace_mode = _orig_workspace_mode or q_row["workspace_mode"]

    # MongoDB fallback for metadata resolution
    try:
        from database.mongo_engine import get_mongo_engine as _mge_meta
        _mm = _mge_meta()
        if _mm and _mm.db is not None:
            _mtf = _mm._build_tenant_filter(owner_username=owner_u, operator_id=target_op, tenant_id=tenant_id)
            _mr_q: Dict[str, Any] = {"$or": [{"id": req.reply_id}, {"reply_id": req.reply_id}, {"lead_id": req.reply_id}]}
            if _rep_sender_email:
                _mr_q["$or"].append({"sender_email": _rep_sender_email})
            if _mtf:
                _mr_q = {"$and": [_mr_q, _mtf]}
            _mr_doc = _mm.db.inbox_replies.find_one(_mr_q)
            if _mr_doc:
                orig_subj = orig_subj or _mr_doc.get("subject")
                orig_msg_id = orig_msg_id or _mr_doc.get("message_id")
                _rep_lead_id = _rep_lead_id or _mr_doc.get("lead_id")
                _rep_sender_email = (_mr_doc.get("sender_email") or _rep_sender_email).strip().lower()
                _orig_workspace_mode = _orig_workspace_mode or _mr_doc.get("workspace_mode")
            _mo_q: Dict[str, Any] = {"$or": [{"id": req.reply_id}, {"queue_id": req.reply_id}, {"lead_id": _rep_lead_id or req.reply_id}]}
            if _mtf:
                _mo_q = {"$and": [_mo_q, _mtf]}
            _mo_doc = _mm.db.outreach.find_one(_mo_q)
            if _mo_doc:
                _rep_queue_id = _rep_queue_id or _mo_doc.get("id") or _mo_doc.get("queue_id")
                _rep_lead_id = _rep_lead_id or _mo_doc.get("lead_id")
                orig_subj = orig_subj or _mo_doc.get("subject")
                orig_msg_id = orig_msg_id or _mo_doc.get("message_id")
                _orig_mailbox_used = _orig_mailbox_used or _mo_doc.get("mailbox_used")
                _orig_workspace_mode = _orig_workspace_mode or _mo_doc.get("workspace_mode")
    except Exception:
        pass

    # Prefer the exact originating mailbox (`_orig_mailbox_used`) when available, else workspace_mode rotator
    mb_avail = None
    if _orig_mailbox_used:
        try:
            all_user_mbs = rotator.find_fallback_mailboxes(
                exclude_ids=[],
                operator_id=target_op,
                owner_username=owner_u,
                tenant_id=tenant_id,
                workspace_mode=_orig_workspace_mode,
            )
            mb_avail = next(
                (m for m in all_user_mbs if (m.get("email_address") or "").strip().lower() == str(_orig_mailbox_used).strip().lower()),
                None,
            )
        except Exception:
            mb_avail = None
    if not mb_avail:
        mb_avail = rotator.get_next_available_mailbox(
            operator_id=target_op,
            owner_username=owner_u,
            tenant_id=tenant_id,
            workspace_mode=_orig_workspace_mode,
        )
    if not mb_avail:
        raise HTTPException(status_code=400, detail="No active sending mailbox with remaining quota available.")

    mb = dict(mb_avail)
    mb_id = mb.get("id") or mb.get("mailbox_id")
    sender = (mb.get("email_address") or "").strip()
    smtp_host = (mb.get("smtp_host") or "").strip() or ("graph.microsoft.com" if (mb.get("provider") or "").lower() == "microsoft365" else "smtp.gmail.com")
    smtp_port = int(mb.get("smtp_port") or (443 if (mb.get("provider") or "").lower() == "microsoft365" else 587))
    smtp_user = (mb.get("smtp_username") or sender).strip()
    raw_pwd = mb.get("smtp_password") or ""
    smtp_pwd = re.sub(r'\s+', '', raw_pwd)

    orig_subj = orig_subj or "Response to your inquiry"
    subject = orig_subj if orig_subj.lower().startswith("re:") else f"Re: {orig_subj}"

    display_name = (mb.get("display_name") or "").strip()

    mb_prov = (mb.get("provider") or "google").strip().lower()
    if mb_prov == "gmail":
        mb_prov = "google"

    mailbox_webhook = (mb.get("webhook_url") or "").strip()
    env_webhook = (
        (os.getenv("GMAIL_WEBHOOK_URL", "").strip() or os.getenv("OUTBOUND_RELAY_WEBHOOK_URL", "").strip())
        if mb_prov in ("google", "")
        else os.getenv("OUTBOUND_RELAY_WEBHOOK_URL", "").strip()
    )
    active_webhook = mailbox_webhook or env_webhook

    enforce_active_plan(current_user)
    try:
        get_user_manager().check_and_consume_quota(target_op, quota_type="send", amount=1, consume=False)
    except PermissionError as q_err:
        raise HTTPException(status_code=403, detail=str(q_err))
    except Exception:
        pass

    dispatched = False
    dispatched_via_str = "SMTP"
    webhook_err = None
    used_mb = mb

    import html as _hr_html_mod
    from email.mime.multipart import MIMEMultipart as _HRMultipart
    _hr_paras = [p.strip() for p in re.split(r"\n\s*\n", (req.response_body or "").strip()) if p.strip()]
    _hr_html_body = (
        '<div style="font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\',Roboto,Arial,sans-serif;'
        'font-size:14px;line-height:1.55;color:#111827;">'
        + "".join(f'<p style="margin:0 0 12px 0;">{_hr_html_mod.escape(p).replace(chr(10), "<br>")}</p>' for p in _hr_paras)
        + "</div>"
    )

    def _try_hr_webhook(wh_url: str, from_addr: str, disp: str) -> tuple[bool, Optional[str]]:
        from core.outreach.approval_gate import _send_webhook_request
        payload = {
            "secret": os.getenv("GMAIL_WEBHOOK_SECRET", "NEXUS_PULSE_2026"),
            "to": req.recipient.strip(),
            "recipient": req.recipient.strip(),
            "subject": subject,
            "body": req.response_body,
            "text_body": req.response_body,
            "sender_name": disp or "H.Huddair",
            "from_name": disp or "H.Huddair",
            "from_email": from_addr,
            "reply_to": from_addr,
            "mailbox_id": str(mb_id or ""),
            "user_id": str(target_op or ""),
            "provider": mb_prov,
        }
        if mb_prov not in ("google", "gmail", ""):
            payload["html_body"] = _hr_html_body
        try:
            resp_json = _send_webhook_request(wh_url, payload, max_retries=2)
            if isinstance(resp_json, dict) and str(resp_json.get("status", "")).strip().lower() in ("success", "ok", "sent", "delivered", "accepted", "queued"):
                return True, None
            err_w = resp_json.get("message") or resp_json.get("error") if isinstance(resp_json, dict) else str(resp_json)
            return False, str(err_w)
        except Exception as wh_e:
            return False, str(wh_e)

    def _build_hr_mime(from_addr: str, disp: str) -> Any:
        m = _HRMultipart("alternative")
        m["From"] = formataddr((disp, from_addr)) if disp else from_addr
        m["Reply-To"] = formataddr((disp, from_addr)) if disp else from_addr
        m["To"] = req.recipient.strip()
        m["Subject"] = subject
        m["Date"] = formatdate(localtime=True)
        sender_domain = from_addr.split("@")[-1] if "@" in from_addr else "gmail.com"
        m["Message-ID"] = make_msgid(domain=sender_domain)
        if orig_msg_id:
            m["In-Reply-To"] = orig_msg_id
            m["References"] = orig_msg_id
        m.attach(MIMEText(req.response_body, "plain", "utf-8"))
        m.attach(MIMEText(_hr_html_body, "html", "utf-8"))
        return m

    if active_webhook:
        ok_hw, err_hw = _try_hr_webhook(active_webhook, sender, display_name)
        if ok_hw:
            dispatched = True
            dispatched_via_str = "WEBHOOK"
            logger.info(f"[HOT REPLY WEBHOOK SUCCESS] Response sent via webhook to {req.recipient}")
        else:
            webhook_err = err_hw
            logger.warning(f"[HOT REPLY WEBHOOK NON-SUCCESS] {webhook_err}. Falling back to SMTP...")

    if not dispatched:
        last_hr_err = None
        sent_hr = False
        if mb_prov == "microsoft365":
            from core.outreach.m365_graph import send_m365_https_mail
            m365_hr = send_m365_https_mail(
                mb,
                to_email=req.recipient.strip(),
                subject=subject,
                body_text=req.response_body,
                reply_to=sender,
                in_reply_to=orig_msg_id or "",
            )
            if m365_hr.get("ok"):
                sent_hr = True
                dispatched = True
                dispatched_via_str = m365_hr.get("transport", "M365_GRAPH_443")
            else:
                last_hr_err = RuntimeError(m365_hr.get("detail") or "Microsoft 365 HTTPS 443 send failed.")
        elif smtp_user and smtp_pwd:
            msg = _build_hr_mime(sender, display_name)
            from core.outreach.inbox_rotator import build_smtp_transport_candidates, classify_mail_error
            smtp_deadline = time.monotonic() + 14.0
            last_hh, last_hp = smtp_host, smtp_port
            max_hcands = 10 if mb_prov == "custom_smtp" else 5
            for h_host, h_port, h_sec in build_smtp_transport_candidates(
                sender, provider=mb_prov, primary_host=smtp_host, primary_port=smtp_port, primary_security=mb.get("smtp_security", "")
            )[:max_hcands]:
                if time.monotonic() >= smtp_deadline:
                    last_hr_err = TimeoutError("SMTP hot-reply exceeded 14s budget")
                    break
                last_hh, last_hp = h_host, h_port
                server = None
                try:
                    if h_sec == "ssl" or h_port == 465:
                        server = smtplib.SMTP_SSL(h_host, h_port, timeout=4.5)
                        server.ehlo()
                    else:
                        server = smtplib.SMTP(h_host, h_port, timeout=4.5)
                        server.ehlo()
                        if h_sec != "plain":
                            server.starttls()
                            server.ehlo()

                    server.login(smtp_user, smtp_pwd)
                    send_errs = server.sendmail(sender, [req.recipient.strip()], msg.as_string())
                    server.quit()
                    if send_errs:
                        raise smtplib.SMTPException(f"Recipients refused by server: {send_errs}")
                    sent_hr = True
                    dispatched_via_str = "SMTP"
                    break
                except Exception as e:
                    last_hr_err = e
                    try:
                        if server:
                            server.close()
                    except Exception:
                        pass
                    if isinstance(e, (TimeoutError, ConnectionRefusedError, OSError, smtplib.SMTPConnectError, smtplib.SMTPServerDisconnected)) or "starttls" in str(e).lower() or "ssl" in str(e).lower():
                        continue
                    break
            if not sent_hr and mb_prov == "custom_smtp" and last_hr_err is not None:
                last_hr_err = RuntimeError(classify_mail_error(last_hr_err, last_hh, last_hp)[1])

        if not sent_hr and mb_prov in ("google", "") and env_webhook and env_webhook != active_webhook:
            ok_rel, err_rel = _try_hr_webhook(env_webhook, sender, display_name)
            if ok_rel:
                sent_hr = True
                dispatched = True
                dispatched_via_str = "WEBHOOK"
            elif err_rel:
                webhook_err = err_rel

        if not sent_hr:
            for alt_mb in rotator.find_fallback_mailboxes(
                exclude_ids=[str(mb_id or ""), sender],
                operator_id=target_op,
                owner_username=owner_u,
                tenant_id=tenant_id,
            )[:2]:
                alt_prov = (alt_mb.get("provider") or "google").strip().lower()
                if alt_prov == "gmail":
                    alt_prov = "google"
                alt_wh = (alt_mb.get("webhook_url") or "").strip() if alt_prov in ("google", "") else ""
                alt_sender = (alt_mb.get("email_address") or "").strip()
                alt_disp = (alt_mb.get("display_name") or "").strip()
                if alt_prov == "microsoft365":
                    from core.outreach.m365_graph import send_m365_https_mail
                    alt_m365 = send_m365_https_mail(
                        alt_mb,
                        to_email=req.recipient.strip(),
                        subject=subject,
                        body_text=req.response_body,
                        reply_to=alt_sender,
                        in_reply_to=orig_msg_id or "",
                    )
                    if alt_m365.get("ok"):
                        used_mb = alt_mb
                        mb_id = alt_mb.get("id") or alt_mb.get("mailbox_id")
                        sender = alt_sender
                        sent_hr = True
                        dispatched = True
                        dispatched_via_str = alt_m365.get("transport", "M365_GRAPH_443")
                        break
                    continue
                if alt_wh:
                    ok_aw, _ = _try_hr_webhook(alt_wh, alt_sender, alt_disp)
                    if ok_aw:
                        used_mb = alt_mb
                        mb_id = alt_mb.get("id") or alt_mb.get("mailbox_id")
                        sender = alt_sender
                        sent_hr = True
                        dispatched = True
                        dispatched_via_str = "WEBHOOK"
                        break
                alt_pwd = re.sub(r'\s+', '', alt_mb.get("smtp_password") or "")
                alt_user = (alt_mb.get("smtp_username") or alt_sender).strip()
                if alt_user and alt_pwd:
                    from core.outreach.inbox_rotator import build_smtp_transport_candidates
                    alt_msg = _build_hr_mime(alt_sender, alt_disp)
                    for ah, ap, asec in build_smtp_transport_candidates(alt_sender, provider=alt_prov, primary_host=alt_mb.get("smtp_host", ""), primary_port=int(alt_mb.get("smtp_port") or 587))[:5]:
                        srv = None
                        try:
                            if asec == "ssl" or ap == 465:
                                srv = smtplib.SMTP_SSL(ah, ap, timeout=4.5)
                                srv.ehlo()
                            else:
                                srv = smtplib.SMTP(ah, ap, timeout=4.5)
                                srv.ehlo()
                                if asec != "plain":
                                    srv.starttls()
                                    srv.ehlo()
                            srv.login(alt_user, alt_pwd)
                            srv.sendmail(alt_sender, [req.recipient.strip()], alt_msg.as_string())
                            srv.quit()
                            used_mb = alt_mb
                            mb_id = alt_mb.get("id") or alt_mb.get("mailbox_id")
                            sender = alt_sender
                            sent_hr = True
                            dispatched_via_str = "SMTP"
                            break
                        except Exception:
                            try:
                                if srv:
                                    srv.close()
                            except Exception:
                                pass
                    if sent_hr:
                        break

        if mb_prov != "microsoft365" and ((not sent_hr and not smtp_user) or (not sent_hr and not smtp_pwd and not active_webhook and not last_hr_err)):
            err_detail = f"Mailbox '{sender}' is missing SMTP credentials."
            if webhook_err:
                err_detail += f" (Webhook attempt also failed: {webhook_err})"
            raise HTTPException(status_code=400, detail=err_detail)

        if not sent_hr:
            e = last_hr_err or RuntimeError("Hot-reply dispatch failed.")
            err_msg = str(e) if (mb_prov in ("custom_smtp", "microsoft365") and isinstance(e, RuntimeError)) else f"{type(e).__name__}: {str(e)}"
            if webhook_err:
                err_msg += f" (Webhook attempt also failed: {webhook_err})"
            logger.error(f"[HOT REPLY FAILED] Error transmitting to {req.recipient}: {err_msg}", exc_info=True)
            raise HTTPException(status_code=500, detail=f"Dispatch failed: {err_msg}")

    rotator.record_email_dispatched(mb_id or sender, operator_id=target_op, owner_username=owner_u, tenant_id=tenant_id)
    try:
        get_user_manager().check_and_consume_quota(target_op, quota_type="send", amount=1, consume=True)
    except Exception:
        pass

    now_iso = datetime.now(timezone.utc).isoformat()
    with db.get_connection() as conn:
        sq_scope = " AND (lower(owner_username) = ? OR operator_id = ? OR tenant_id = ?)" if (owner_u or target_op or tenant_id) else ""
        sq_scope_params = [owner_u, target_op, tenant_id] if sq_scope else []

        if _rep_lead_id:
            conn.execute(
                f"UPDATE inbox_replies SET status = 'RESOLVED' WHERE (id = ? OR lead_id = ?) {sq_scope}",
                [req.reply_id, _rep_lead_id] + sq_scope_params
            )
        elif req.reply_id:
            conn.execute(
                f"UPDATE inbox_replies SET status = 'RESOLVED' WHERE id = ? {sq_scope}",
                [req.reply_id] + sq_scope_params
            )
        elif _rep_sender_email:
            conn.execute(
                f"UPDATE inbox_replies SET status = 'RESOLVED' WHERE lower(sender_email) = ? {sq_scope}",
                [_rep_sender_email] + sq_scope_params
            )

        if _rep_queue_id:
            conn.execute(
                f"UPDATE outreach_queue SET status = 'CLOSED', replied_at = COALESCE(replied_at, CURRENT_TIMESTAMP) WHERE id = ? {sq_scope}",
                [_rep_queue_id] + sq_scope_params
            )
        elif _rep_lead_id:
            conn.execute(
                f"UPDATE outreach_queue SET status = 'CLOSED', replied_at = COALESCE(replied_at, CURRENT_TIMESTAMP) WHERE lead_id = ? {sq_scope}",
                [_rep_lead_id] + sq_scope_params
            )
        elif req.reply_id:
            conn.execute(
                f"UPDATE outreach_queue SET status = 'CLOSED', replied_at = COALESCE(replied_at, CURRENT_TIMESTAMP) WHERE id = ? {sq_scope}",
                [req.reply_id] + sq_scope_params
            )
        elif _rep_sender_email:
            conn.execute(
                f"UPDATE outreach_queue SET status = 'CLOSED', replied_at = COALESCE(replied_at, CURRENT_TIMESTAMP) WHERE lower(recipient) = ? {sq_scope}",
                [_rep_sender_email] + sq_scope_params
            )
        conn.commit()

    # Persist outbound turn + Converted/CLOSED status strictly for this lead in MongoDB Atlas
    try:
        from database.mongo_engine import get_mongo_engine as _mge_conv
        _mc = _mge_conv()
        if _mc and _mc.db is not None:
            _mc.record_outbound_thread_reply(
                reply_id=req.reply_id,
                queue_id=_rep_queue_id,
                lead_id=_rep_lead_id,
                recipient_email=_rep_sender_email or req.recipient,
                subject=subject,
                response_body=req.response_body,
                owner_username=owner_u,
                operator_id=target_op,
                tenant_id=tenant_id,
                dispatched_via=dispatched_via_str,
                sender_email=sender,
            )
            _mc.log_audit_event(
                action="HOT_REPLY_CONVERTED",
                operator_id=target_op,
                owner_username=owner_u,
                detail=f"Sent hot reply to {_rep_sender_email or req.recipient} via {dispatched_via_str} (lead_id={_rep_lead_id or req.reply_id})",
                tenant_id=tenant_id,
            )
    except Exception:
        pass

    return {
        "success": True,
        "reply_id": req.reply_id,
        "lead_id": _rep_lead_id,
        "queue_id": _rep_queue_id,
        "recipient": req.recipient,
        "dispatched_from": sender,
        "dispatched_via": dispatched_via_str,
        "inbox_used": sender,
        "status": "SENT",
        "stage": "Converted"
    }


@router.post("/outreach/lead-status")
def update_outreach_lead_status(req: UpdateLeadStatusRequest, current_user: Dict[str, Any] = Depends(get_current_user)):
    """Advances or updates the status of an outreach queue item in the Kanban CRM, strictly scoped per user."""
    db = get_db_engine()
    op_id = current_user["id"]
    owner_u = (current_user.get("username") or "").strip().lower()
    tenant_id = (current_user.get("tenant_id") or op_id or "").strip()
    raw_status = req.status.upper().strip()
    new_status = "CLOSED" if raw_status in ("CONVERTED", "WON", "CLOSED") else raw_status
    _queue_id = req.queue_id
    now_iso = datetime.now(timezone.utc).isoformat()

    is_converted = (new_status == "CLOSED")
    is_hot_flag = 1 if new_status == "HOT_LEAD" else 0
    mongo_set: Dict[str, Any] = {"status": new_status, "updated_at": now_iso}
    if is_converted:
        mongo_set["is_hot_lead"] = 0
        mongo_set["converted_at"] = now_iso
        mongo_set["replied_at"] = now_iso
    elif new_status == "HOT_LEAD":
        mongo_set["is_hot_lead"] = 1

    with db.get_connection() as conn:
        row = conn.execute("SELECT id, lead_id, recipient, operator_id, owner_username, tenant_id FROM outreach_queue WHERE id = ?", (_queue_id,)).fetchone()
        if not row:
            # Check MongoDB Atlas when record is not yet in SQLite cache
            try:
                from database.mongo_engine import get_mongo_engine as _mge
                _m = _mge()
                if _m and _m.db is not None:
                    _mdoc = _m.db.outreach.find_one({"$or": [{"id": _queue_id}, {"queue_id": _queue_id}]})
                    if _mdoc:
                        _mdoc_owner = (_mdoc.get("owner_username") or "").strip().lower()
                        _mdoc_op = (_mdoc.get("operator_id") or "").strip()
                        _mdoc_tid = (_mdoc.get("tenant_id") or "").strip()
                        if (_mdoc_owner or _mdoc_op or _mdoc_tid) and _mdoc_owner != owner_u and _mdoc_op != op_id and _mdoc_tid != tenant_id:
                            raise HTTPException(status_code=403, detail="Access denied: You cannot update outreach for another workspace.")
                        _m.db.outreach.update_one(
                            {"_id": _mdoc["_id"]},
                            {"$set": mongo_set}
                        )
                        if is_converted:
                            _tf = _m._build_tenant_filter(owner_username=owner_u, operator_id=op_id, tenant_id=tenant_id)
                            _lid = _mdoc.get("lead_id")
                            _rep_or = [{"id": _queue_id}, {"queue_id": _queue_id}]
                            if _lid:
                                _rep_or.append({"lead_id": _lid})
                            elif _mdoc.get("recipient"):
                                _rep_or.append({"sender_email": (_mdoc.get("recipient") or "").lower()})
                            _m.db.inbox_replies.update_many(
                                {"$and": [{"$or": _rep_or}, _tf]} if _tf else {"$or": _rep_or},
                                {"$set": {"status": "RESOLVED", "is_hot_lead": 0, "updated_at": now_iso}}
                            )
                            if _lid:
                                _m.db.leads.update_one(
                                    {"$and": [{"$or": [{"lead_id": _lid}, {"id": _lid}]}, _tf]} if _tf else {"$or": [{"lead_id": _lid}, {"id": _lid}]},
                                    {"$set": {"status": "converted", "is_hot_lead": 0, "converted_at": now_iso, "updated_at": now_iso}}
                                )
                        return {"success": True, "queue_id": _queue_id, "status": new_status}
            except HTTPException:
                raise
            except Exception:
                pass
            raise HTTPException(status_code=404, detail="Queue item not found.")
        row_owner = (row["owner_username"] or "").strip().lower()
        row_op = (row["operator_id"] or "").strip()
        row_tid = (row["tenant_id"] or "").strip() if "tenant_id" in row.keys() else ""
        if (row_owner or row_op or row_tid) and row_owner != owner_u and row_op != op_id and row_tid != tenant_id:
            raise HTTPException(status_code=403, detail="Access denied: You cannot update outreach for another workspace.")
        if is_converted:
            conn.execute(
                "UPDATE outreach_queue SET status = ?, replied_at = COALESCE(replied_at, CURRENT_TIMESTAMP) WHERE id = ?",
                (new_status, _queue_id)
            )
            if row["lead_id"]:
                conn.execute("UPDATE inbox_replies SET status = 'RESOLVED' WHERE lead_id = ? AND (lower(owner_username) = ? OR operator_id = ?)", (row["lead_id"], owner_u, op_id))
            elif row["recipient"]:
                conn.execute("UPDATE inbox_replies SET status = 'RESOLVED' WHERE lower(sender_email) = ? AND (lower(owner_username) = ? OR operator_id = ?)", (row["recipient"].lower(), owner_u, op_id))
        else:
            conn.execute("UPDATE outreach_queue SET status = ? WHERE id = ?", (new_status, _queue_id))
        conn.commit()
    # Dual-write to MongoDB Atlas so status is durable across container restarts
    try:
        from database.mongo_engine import get_mongo_engine as _mge2
        _m2 = _mge2()
        if _m2 and _m2.db is not None:
            _tf2 = _m2._build_tenant_filter(owner_username=owner_u, operator_id=op_id, tenant_id=tenant_id)
            _oq2 = {"$and": [{"$or": [{"id": _queue_id}, {"queue_id": _queue_id}]}, _tf2]} if _tf2 else {"$or": [{"id": _queue_id}, {"queue_id": _queue_id}]}
            _m2.db.outreach.update_one(_oq2, {"$set": mongo_set})
            if row["lead_id"]:
                _lead_st = "converted" if is_converted else ("hot_lead" if new_status == "HOT_LEAD" else new_status.lower())
                _m2.db.leads.update_one(
                    {"$and": [{"$or": [{"lead_id": row["lead_id"]}, {"id": row["lead_id"]}]}, _tf2]} if _tf2 else {"$or": [{"lead_id": row["lead_id"]}, {"id": row["lead_id"]}]},
                    {"$set": {"status": _lead_st, "is_hot_lead": is_hot_flag, "updated_at": now_iso, **({"converted_at": now_iso} if is_converted else {})}}
                )
            if is_converted:
                _rep_or2 = [{"id": _queue_id}, {"queue_id": _queue_id}]
                if row["lead_id"]:
                    _rep_or2.append({"lead_id": row["lead_id"]})
                elif row["recipient"]:
                    _rep_or2.append({"sender_email": row["recipient"].lower()})
                _m2.db.inbox_replies.update_many(
                    {"$and": [{"$or": _rep_or2}, _tf2]} if _tf2 else {"$or": _rep_or2},
                    {"$set": {"status": "RESOLVED", "is_hot_lead": 0, "updated_at": now_iso}}
                )
    except Exception:
        pass
    return {"success": True, "queue_id": _queue_id, "status": new_status}


class PipelineCardActionRequest(BaseModel):
    action: str = Field(..., description="archive | unarchive | move_converted | move_sent | retry_gate | delete")


class PipelineBulkActionRequest(BaseModel):
    action: str = Field(..., description="archive_dispatched | delete_dispatched | retry_failed | unarchive_all")
    workspace_mode: Optional[str] = Field(default="google")


def _user_owns_pipeline_doc(doc_or_row: Dict[str, Any], current_user: Dict[str, Any]) -> bool:
    op_id = (current_user.get("id") or "").strip()
    owner_u = (current_user.get("username") or "").strip().lower()
    tenant_id = (current_user.get("tenant_id") or op_id or "").strip()
    is_admin = current_user.get("role") == "admin"

    d_owner = str(doc_or_row.get("owner_username") or "").strip().lower()
    d_op = str(doc_or_row.get("operator_id") or "").strip()
    d_tid = str(doc_or_row.get("tenant_id") or "").strip()

    if not d_owner and not d_op and not d_tid:
        return is_admin
    if is_admin and (d_owner in ("admin", "") and d_op in ("admin", "global", "") and d_tid in ("admin", "global", "")):
        return True
    return (
        (bool(owner_u) and d_owner == owner_u)
        or (bool(op_id) and d_op == op_id)
        or (bool(tenant_id) and d_tid == tenant_id)
    )


@router.post("/outreach/pipeline/bulk-action")
def bulk_pipeline_action(req: PipelineBulkActionRequest, current_user: Dict[str, Any] = Depends(get_current_user)):
    """Executes mode-scoped bulk pipeline housekeeping (archive_dispatched, retry_failed, unarchive_all, delete_dispatched) strictly isolated per user."""
    act = (req.action or "").strip().lower()
    valid_actions = {"archive_dispatched", "delete_dispatched", "retry_failed", "unarchive_all"}
    if act not in valid_actions:
        raise HTTPException(status_code=400, detail=f"Unsupported bulk pipeline action '{req.action}'.")

    from database.mongo_engine import normalize_workspace_mode, build_mode_filter
    mode_norm = normalize_workspace_mode(req.workspace_mode or "google")
    now_iso = datetime.now(timezone.utc).isoformat()
    db = get_db_engine()
    op_id = (current_user.get("id") or "").strip()
    owner_u = (current_user.get("username") or "").strip().lower()
    tenant_id = (current_user.get("tenant_id") or op_id or "").strip()
    affected = 0

    try:
        mongo = get_mongo_engine()
        if mongo and mongo.db is not None:
            scope_f = mongo.build_scope_filter(current_user=current_user)
            mode_f = build_mode_filter(mode_norm, allow_shared=False)
            q_parts: List[Dict[str, Any]] = []
            if scope_f:
                q_parts.append(scope_f)
            if mode_f:
                q_parts.append(mode_f)
            if act in ("archive_dispatched", "delete_dispatched"):
                q_parts.append({"status": {"$in": ["SENT", "DISPATCHED"]}})
            elif act == "retry_failed":
                q_parts.append({"$or": [
                    {"status": {"$in": ["FAILED", "DISPATCH_FAILED", "BOUNCED", "ERROR"]}},
                    {"dispatch_error": {"$exists": True, "$nin": ["", None]}},
                ]})
            elif act == "unarchive_all":
                q_parts.append({"$or": [{"status": "ARCHIVED"}, {"archived": True}]})
            q_mongo = {"$and": q_parts} if len(q_parts) > 1 else (q_parts[0] if q_parts else {})
            docs = list(mongo.db.outreach.find(q_mongo, {"_id": 1, "id": 1, "queue_id": 1, "lead_id": 1, "status": 1, "previous_status": 1}))
            if docs:
                doc_oids = [d["_id"] for d in docs]
                if act == "archive_dispatched":
                    for d in docs:
                        prev_st = str(d.get("status") or "SENT").upper()
                        mongo.db.outreach.update_one(
                            {"_id": d["_id"]},
                            {"$set": {"status": "ARCHIVED", "archived": True, "previous_status": prev_st, "archived_at": now_iso, "updated_at": now_iso}},
                        )
                    affected = len(doc_oids)
                elif act == "delete_dispatched":
                    res_del = mongo.db.outreach.delete_many({"_id": {"$in": doc_oids}})
                    affected = int(res_del.deleted_count)
                elif act == "retry_failed":
                    res_up = mongo.db.outreach.update_many(
                        {"_id": {"$in": doc_oids}},
                        {"$set": {"status": "PENDING_APPROVAL", "archived": False, "dispatch_error": "", "bounce_reason": "", "updated_at": now_iso}},
                    )
                    affected = int(res_up.modified_count or len(doc_oids))
                elif act == "unarchive_all":
                    for d in docs:
                        rest_st = str(d.get("previous_status") or "SENT").upper()
                        if rest_st == "ARCHIVED":
                            rest_st = "SENT"
                        mongo.db.outreach.update_one(
                            {"_id": d["_id"]},
                            {"$set": {"status": rest_st, "archived": False, "updated_at": now_iso}},
                        )
                    affected = len(doc_oids)
    except Exception as _mb_err:
        logger.warning(f"[PIPELINE:BULK] MongoDB bulk action notice: {_mb_err}")

    # Mirror in local SQLite cache if rows exist (for test/offline mode)
    with db.get_connection() as conn:
        rows = conn.execute(
            "SELECT id, status, bounce_reason, operator_id, owner_username, COALESCE(tenant_id, operator_id) as tenant_id, COALESCE(workspace_mode, 'google') as workspace_mode FROM outreach_queue"
        ).fetchall()
        matched_ids = []
        for r in rows:
            rd = dict(r)
            if normalize_workspace_mode(rd.get("workspace_mode")) != mode_norm:
                continue
            if not _user_owns_pipeline_doc(rd, current_user):
                continue
            st_u = str(rd.get("status") or "").upper().strip()
            if act in ("archive_dispatched", "delete_dispatched") and st_u in ("SENT", "DISPATCHED"):
                matched_ids.append(rd["id"])
            elif act == "retry_failed" and (st_u in ("FAILED", "DISPATCH_FAILED", "BOUNCED", "ERROR") or bool(str(rd.get("bounce_reason") or "").strip())):
                matched_ids.append(rd["id"])
            elif act == "unarchive_all" and st_u == "ARCHIVED":
                matched_ids.append(rd["id"])
        if matched_ids:
            ph = ",".join(["?"] * len(matched_ids))
            if act == "archive_dispatched":
                conn.execute(f"UPDATE outreach_queue SET status = 'ARCHIVED' WHERE id IN ({ph})", matched_ids)
            elif act == "delete_dispatched":
                conn.execute(f"DELETE FROM outreach_queue WHERE id IN ({ph})", matched_ids)
            elif act == "retry_failed":
                conn.execute(f"UPDATE outreach_queue SET status = 'PENDING_APPROVAL', bounce_reason = NULL, bounced_at = NULL WHERE id IN ({ph})", matched_ids)
            elif act == "unarchive_all":
                conn.execute(f"UPDATE outreach_queue SET status = 'SENT' WHERE id IN ({ph})", matched_ids)
            conn.commit()
            if affected == 0:
                affected = len(matched_ids)

    return {"success": True, "action": act, "workspace_mode": mode_norm, "affected_count": affected}


@router.post("/outreach/pipeline/{queue_id}/action")
def single_pipeline_card_action(queue_id: str, req: PipelineCardActionRequest, current_user: Dict[str, Any] = Depends(get_current_user)):
    """Executes an individual card action (archive, unarchive, move_converted, move_sent, retry_gate, delete) strictly scoped per user in live MongoDB."""
    act = (req.action or "").strip().lower()
    valid_actions = {"archive", "unarchive", "move_converted", "move_sent", "retry_gate", "delete"}
    if act not in valid_actions:
        raise HTTPException(status_code=400, detail=f"Unsupported pipeline action '{req.action}'.")

    now_iso = datetime.now(timezone.utc).isoformat()
    db = get_db_engine()
    op_id = (current_user.get("id") or "").strip()
    owner_u = (current_user.get("username") or "").strip().lower()
    tenant_id = (current_user.get("tenant_id") or op_id or "").strip()
    found_any = False
    new_status = ""
    target_lead_id = ""
    target_recipient = ""

    # 1. Live MongoDB check & update
    try:
        mongo = get_mongo_engine()
        if mongo and mongo.db is not None:
            mdoc = mongo.db.outreach.find_one({"$or": [{"id": queue_id}, {"queue_id": queue_id}]})
            if mdoc:
                if not _user_owns_pipeline_doc(mdoc, current_user):
                    raise HTTPException(status_code=403, detail="Access denied: pipeline card belongs to another workspace.")
                found_any = True
                target_lead_id = str(mdoc.get("lead_id") or "")
                target_recipient = str(mdoc.get("recipient") or "").strip().lower()
                cur_st = str(mdoc.get("status") or "SENT").upper().strip()
                tf = mongo._build_tenant_filter(owner_username=owner_u, operator_id=op_id, tenant_id=tenant_id)
                if act == "delete":
                    mongo.db.outreach.delete_one({"_id": mdoc["_id"]})
                    new_status = "DELETED"
                elif act == "archive":
                    prev_st = cur_st if cur_st != "ARCHIVED" else str(mdoc.get("previous_status") or "SENT")
                    new_status = "ARCHIVED"
                    mongo.db.outreach.update_one(
                        {"_id": mdoc["_id"]},
                        {"$set": {"status": "ARCHIVED", "archived": True, "previous_status": prev_st, "archived_at": now_iso, "updated_at": now_iso}},
                    )
                elif act == "unarchive":
                    rest_st = str(mdoc.get("previous_status") or "SENT").upper().strip()
                    if rest_st in ("", "ARCHIVED"):
                        rest_st = "SENT"
                    new_status = rest_st
                    mongo.db.outreach.update_one(
                        {"_id": mdoc["_id"]},
                        {"$set": {"status": rest_st, "archived": False, "updated_at": now_iso}},
                    )
                elif act == "move_converted":
                    new_status = "CLOSED"
                    mongo.db.outreach.update_one(
                        {"_id": mdoc["_id"]},
                        {"$set": {"status": "CLOSED", "archived": False, "is_hot_lead": 0, "converted_at": now_iso, "replied_at": mdoc.get("replied_at") or now_iso, "updated_at": now_iso}},
                    )
                    if target_lead_id:
                        lq = {"$or": [{"lead_id": target_lead_id}, {"id": target_lead_id}]}
                        mongo.db.leads.update_one({"$and": [lq, tf]} if tf else lq, {"$set": {"status": "converted", "is_hot_lead": 0, "converted_at": now_iso, "updated_at": now_iso}})
                elif act == "move_sent":
                    new_status = "SENT"
                    mongo.db.outreach.update_one(
                        {"_id": mdoc["_id"]},
                        {"$set": {"status": "SENT", "archived": False, "is_hot_lead": 0, "updated_at": now_iso}},
                    )
                elif act == "retry_gate":
                    new_status = "PENDING_APPROVAL"
                    mongo.db.outreach.update_one(
                        {"_id": mdoc["_id"]},
                        {"$set": {"status": "PENDING_APPROVAL", "archived": False, "dispatch_error": "", "bounce_reason": "", "updated_at": now_iso}},
                    )
    except HTTPException:
        raise
    except Exception as _ms_err:
        logger.warning(f"[PIPELINE:ACTION] MongoDB single action notice: {_ms_err}")

    # 2. Local SQLite mirror (for test/offline mode)
    with db.get_connection() as conn:
        row = conn.execute(
            "SELECT id, lead_id, recipient, status, operator_id, owner_username, COALESCE(tenant_id, operator_id) as tenant_id FROM outreach_queue WHERE id = ?",
            (queue_id,),
        ).fetchone()
        if row:
            rd = dict(row)
            if not _user_owns_pipeline_doc(rd, current_user):
                raise HTTPException(status_code=403, detail="Access denied: pipeline card belongs to another workspace.")
            found_any = True
            if act == "delete":
                conn.execute("DELETE FROM outreach_queue WHERE id = ?", (queue_id,))
                new_status = "DELETED"
            elif act == "archive":
                conn.execute("UPDATE outreach_queue SET status = 'ARCHIVED' WHERE id = ?", (queue_id,))
                new_status = "ARCHIVED"
            elif act in ("unarchive", "move_sent"):
                conn.execute("UPDATE outreach_queue SET status = 'SENT' WHERE id = ?", (queue_id,))
                new_status = new_status or "SENT"
            elif act == "move_converted":
                conn.execute("UPDATE outreach_queue SET status = 'CLOSED', replied_at = COALESCE(replied_at, CURRENT_TIMESTAMP) WHERE id = ?", (queue_id,))
                new_status = "CLOSED"
            elif act == "retry_gate":
                conn.execute("UPDATE outreach_queue SET status = 'PENDING_APPROVAL', bounce_reason = NULL, bounced_at = NULL WHERE id = ?", (queue_id,))
                new_status = "PENDING_APPROVAL"
            conn.commit()

    if not found_any:
        raise HTTPException(status_code=404, detail="Pipeline item not found.")

    return {"success": True, "queue_id": queue_id, "action": act, "status": new_status}


_INBOUND_WEBHOOK_KNOWN_KEYS = (
    "from", "from_email", "sender_email", "sender", "to_email", "to",
    "subject", "body", "bodyPreview", "body_text", "body_html", "text", "html",
    "receivedAt", "receivedDateTime", "received_at",
    "in_reply_to", "references", "message_id", "internetMessageId",
    "mailbox_id", "user_id", "secret",
)


def _normalize_webhook_timestamp(raw_ts: Any) -> str:
    """Normalizes Make.com / Outlook receivedAt / receivedDateTime into canonical UTC ISO-8601."""
    if not raw_ts:
        return datetime.now(timezone.utc).isoformat()
    s = str(raw_ts).strip()
    if not s:
        return datetime.now(timezone.utc).isoformat()
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    except Exception:
        pass
    try:
        from email.utils import parsedate_to_datetime
        dt2 = parsedate_to_datetime(s)
        if dt2.tzinfo is None:
            dt2 = dt2.replace(tzinfo=timezone.utc)
        return dt2.astimezone(timezone.utc).isoformat()
    except Exception:
        return datetime.now(timezone.utc).isoformat()


def _parse_tolerant_inbound_payload(raw_bytes: bytes, content_type: str = "", query_params: Optional[Dict[str, Any]] = None) -> tuple[Dict[str, Any], str]:
    """
    Fault-tolerant payload parser for Make.com + Outlook HTTPS webhooks.
    Handles strict JSON, raw unescaped control chars/newlines (Outlook bodyPreview),
    unescaped double quotes inside body/subject strings, form-urlencoded payloads, and query params.
    """
    raw_text = (raw_bytes or b"").decode("utf-8", errors="replace").lstrip("\ufeff").strip()
    if not raw_text:
        if query_params:
            return dict(query_params), "query_params"
        return {}, "empty"

    ct_low = (content_type or "").lower()
    if "application/x-www-form-urlencoded" in ct_low and not raw_text.startswith("{"):
        import urllib.parse as _up_wh
        parsed_qs = _up_wh.parse_qs(raw_text, keep_blank_values=True)
        return {k: (v[0] if len(v) == 1 else v) for k, v in parsed_qs.items()}, "form_urlencoded"

    # Pass 1: Strict standard JSON
    try:
        obj = json.loads(raw_text)
        if isinstance(obj, dict):
            return obj, "json_strict"
        if isinstance(obj, list) and obj and isinstance(obj[0], dict):
            return obj[0], "json_strict_array"
    except Exception:
        pass

    # Pass 2: Relaxed JSON (allows raw unescaped \r, \n, \t inside JSON strings)
    try:
        obj = json.loads(raw_text, strict=False)
        if isinstance(obj, dict):
            return obj, "json_relaxed_ctrl"
    except Exception:
        pass

    # Pass 3: Sanitize raw control chars & trailing commas, then retry JSON decode
    try:
        sanitized_txt = re.sub(r",(\s*[}\]])", r"\1", raw_text)
        sanitized_txt = sanitized_txt.replace("\r\n", "\\n").replace("\r", "\\n").replace("\n", "\\n").replace("\t", "\\t")
        sanitized_txt = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", " ", sanitized_txt)
        obj = json.loads(sanitized_txt, strict=False)
        if isinstance(obj, dict):
            return obj, "json_sanitized_ctrl"
    except Exception:
        pass

    # Pass 4: Key-anchored tolerant extractor (survives unescaped double quotes & newlines inside Outlook bodyPreview)
    key_alt = "|".join(re.escape(k) for k in _INBOUND_WEBHOOK_KNOWN_KEYS)
    key_pattern = re.compile(rf'(?:^|[{{,\r\n\s])"({key_alt})"\s*:\s*', re.MULTILINE)
    matches = list(key_pattern.finditer(raw_text))
    if matches:
        extracted: Dict[str, Any] = {}
        end_limit = raw_text.rfind("}")
        if end_limit == -1 or end_limit < matches[-1].end():
            end_limit = len(raw_text)
        for idx, m in enumerate(matches):
            k_name = m.group(1)
            val_start = m.end()
            val_end = matches[idx + 1].start() if idx + 1 < len(matches) else end_limit
            raw_val = raw_text[val_start:val_end].strip()
            # Trim trailing comma left before next key
            while raw_val.endswith(","):
                raw_val = raw_val[:-1].rstrip()
            if not raw_val or raw_val.lower() == "null":
                extracted[k_name] = ""
                continue
            if raw_val.startswith("{") or raw_val.startswith("["):
                try:
                    extracted[k_name] = json.loads(raw_val, strict=False)
                    continue
                except Exception:
                    pass
            if raw_val.startswith('"') and raw_val.endswith('"') and len(raw_val) >= 2:
                inner = raw_val[1:-1]
                inner = (
                    inner.replace("\\r\\n", "\n")
                    .replace("\\n", "\n")
                    .replace("\\r", "\n")
                    .replace("\\t", "\t")
                    .replace('\\"', '"')
                    .replace("\\\\", "\\")
                )
                extracted[k_name] = inner
            else:
                extracted[k_name] = raw_val.strip('"').strip()
        if extracted:
            return extracted, "tolerant_key_extractor"

    # Pass 5: Query string fallback or raw text capture
    if "=" in raw_text and "&" in raw_text and not raw_text.startswith("{"):
        import urllib.parse as _up_wh2
        parsed_qs = _up_wh2.parse_qs(raw_text, keep_blank_values=True)
        if parsed_qs:
            return {k: (v[0] if len(v) == 1 else v) for k, v in parsed_qs.items()}, "form_fallback"

    return {"raw_unparsed_body": raw_text}, "raw_fallback"


@router.post("/webhooks/inbound-reply/{mailbox_id}")
@router.post("/webhooks/inbound-reply")
async def ingest_inbound_reply_webhook(
    request: Request,
    mailbox_id: Optional[str] = None,
    user_id: Optional[str] = Query(None),
    token_secret: Optional[str] = Query(None),
):
    """
    Per-user isolated HTTPS inbound reply webhook (Port 443) for Make.com + Outlook / Microsoft 365
    and Custom SMTP bridges. Fault-tolerantly parses `{ "from", "subject", "body", "receivedAt" }`
    even when Outlook `bodyPreview` contains unescaped quotes, raw line breaks, or special characters,
    persists live to MongoDB `inbox_replies`, and links replies to the owner's Pipeline & Hot Leads.
    """
    raw_bytes = await request.body()
    content_type = request.headers.get("content-type", "")
    query_dict = dict(request.query_params)
    payload, parse_mode = _parse_tolerant_inbound_payload(raw_bytes, content_type=content_type, query_params=query_dict)

    if parse_mode == "raw_fallback":
        logger.error(
            f"[INBOUND_WEBHOOK] Unparseable payload for mailbox_id='{mailbox_id}' "
            f"content_type='{content_type}' bytes={len(raw_bytes)} preview={raw_bytes[:200]!r}"
        )
        raise HTTPException(
            status_code=400,
            detail="Could not parse inbound webhook payload. Send JSON with {from, subject, body, receivedAt}.",
        )
    if parse_mode not in ("json_strict", "json_strict_array"):
        logger.info(
            f"[INBOUND_WEBHOOK] Recovered non-strict payload via '{parse_mode}' for mailbox_id='{mailbox_id}' "
            f"(keys={list(payload.keys())}, bytes={len(raw_bytes)})"
        )

    eff_mb_id = (mailbox_id or str(payload.get("mailbox_id") or "")).strip()
    eff_uid = (user_id or str(payload.get("user_id") or "")).strip()
    eff_to = str(payload.get("to_email") or payload.get("to") or "").strip().lower()
    if not eff_mb_id and not (eff_to and eff_uid):
        logger.error(f"[INBOUND_WEBHOOK] Missing mailbox_id and user_id+to_email (parse_mode={parse_mode}, keys={list(payload.keys())})")
        raise HTTPException(status_code=400, detail="mailbox_id (or user_id + to_email) is required for isolated reply routing.")

    mb_doc: Optional[Dict[str, Any]] = None
    try:
        mongo = get_mongo_engine()
        if mongo and mongo.db is not None:
            if eff_mb_id:
                mb_doc = mongo.db.mailboxes.find_one({"$or": [{"id": eff_mb_id}, {"mailbox_id": eff_mb_id}]})
            elif eff_to and eff_uid:
                mb_doc = mongo.db.mailboxes.find_one({
                    "email_address": eff_to,
                    "$or": [{"operator_id": eff_uid}, {"tenant_id": eff_uid}, {"owner_username": eff_uid.lower()}],
                })
            if mb_doc:
                mb_doc = dict(mb_doc)
                mb_doc.pop("_id", None)
    except Exception as _mb_ex:
        logger.error(f"[INBOUND_WEBHOOK] MongoDB mailbox lookup error for mailbox_id='{eff_mb_id}': {_mb_ex}")
        mb_doc = None

    if not mb_doc:
        with get_db_engine().get_connection() as sconn:
            if eff_mb_id:
                srow = sconn.execute("SELECT * FROM mailbox_rotator WHERE id = ?", (eff_mb_id,)).fetchone()
            else:
                srow = sconn.execute(
                    "SELECT * FROM mailbox_rotator WHERE lower(email_address) = ? AND (operator_id = ? OR tenant_id = ? OR lower(owner_username) = ?)",
                    (eff_to, eff_uid, eff_uid, eff_uid.lower()),
                ).fetchone()
            if srow:
                mb_doc = dict(srow)

    if not mb_doc:
        logger.error(f"[INBOUND_WEBHOOK] Target mailbox not found: mailbox_id='{eff_mb_id}', to='{eff_to}'")
        raise HTTPException(status_code=404, detail=f"Target mailbox '{eff_mb_id or eff_to}' not found for inbound reply webhook.")

    mb_op = str(mb_doc.get("operator_id") or "").strip()
    mb_tid = str(mb_doc.get("tenant_id") or mb_op).strip()
    mb_owner = str(mb_doc.get("owner_username") or "").strip().lower()
    resolved_mb_id = str(mb_doc.get("id") or mb_doc.get("mailbox_id") or eff_mb_id).strip()

    # Enforce strict per-user isolation if user_id was supplied
    if eff_uid:
        allowed_ids = {v for v in (mb_op, mb_tid, mb_owner) if v}
        if eff_uid not in allowed_ids and eff_uid.lower() not in allowed_ids:
            logger.error(f"[INBOUND_WEBHOOK] Forbidden user_id='{eff_uid}' for mailbox_id='{resolved_mb_id}'")
            raise HTTPException(status_code=403, detail="Forbidden: mailbox_id does not belong to the supplied user_id.")

    # Optional per-mailbox or server shared webhook secret verification
    expected_sec = (mb_doc.get("webhook_secret") or os.getenv("INBOUND_WEBHOOK_SECRET", "")).strip()
    supplied_sec = (str(payload.get("secret") or "") or token_secret or request.headers.get("x-webhook-secret", "")).strip()
    if expected_sec and supplied_sec != expected_sec:
        logger.error(f"[INBOUND_WEBHOOK] Secret mismatch for mailbox_id='{resolved_mb_id}'")
        raise HTTPException(status_code=403, detail="Invalid inbound webhook secret.")

    # Extract sender flexibly across {from}, {from_email}, {sender_email}, {sender}, and Make.com nested emailAddress objects
    raw_from = (
        payload.get("from_email")
        or payload.get("sender_email")
        or payload.get("sender")
        or payload.get("from")
        or ""
    )
    if isinstance(raw_from, dict):
        raw_from = (raw_from.get("emailAddress") or {}).get("address") or raw_from.get("address") or raw_from.get("email") or ""
    sender_em = str(raw_from or "").strip().lower()
    if "<" in sender_em and ">" in sender_em:
        from email.utils import parseaddr as _pa_wh
        _, _pa_addr = _pa_wh(sender_em)
        if _pa_addr:
            sender_em = _pa_addr.strip().lower()
    if "@" not in sender_em and sender_em:
        _em_in_from = re.search(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+", sender_em)
        if _em_in_from:
            sender_em = _em_in_from.group(0).strip().lower()
    if not sender_em or "@" not in sender_em:
        logger.error(
            f"[INBOUND_WEBHOOK] Missing valid sender email for mailbox_id='{resolved_mb_id}' "
            f"(parse_mode={parse_mode}, raw_from={raw_from!r}, keys={list(payload.keys())})"
        )
        raise HTTPException(status_code=400, detail="Valid 'from' / 'from_email' / 'sender_email' address is required.")

    raw_b_val = payload.get("body")
    if isinstance(raw_b_val, dict):
        raw_b_val = raw_b_val.get("content") or raw_b_val.get("text") or ""
    raw_body = str(
        raw_b_val
        or payload.get("text")
        or payload.get("bodyPreview")
        or payload.get("body_text")
        or ""
    ).strip()
    html_src = str(
        payload.get("html")
        or payload.get("body_html")
        or (raw_body if ("<html" in raw_body.lower() or "<div" in raw_body.lower() or "<p>" in raw_body.lower() or "<br" in raw_body.lower()) else "")
    )
    if (not raw_body or raw_body == html_src) and html_src:
        import html as _h_wh
        txt_h = re.sub(r"<style[^>]*>.*?</style>|<script[^>]*>.*?</script>", " ", html_src, flags=re.IGNORECASE | re.DOTALL)
        txt_h = re.sub(r"<br\s*/?>|</p>|</div>|</tr>|</li>", "\n", txt_h, flags=re.IGNORECASE)
        txt_h = re.sub(r"<[^>]+>", " ", txt_h)
        raw_body = re.sub(r"\n{3,}", "\n\n", _h_wh.unescape(txt_h)).strip()
    if not raw_body:
        raw_body = "(Empty reply body)"

    subj_clean = str(payload.get("subject") or "Re: Inquiry").strip() or "Re: Inquiry"
    received_iso = _normalize_webhook_timestamp(
        payload.get("receivedAt") or payload.get("receivedDateTime") or payload.get("received_at")
    )
    msg_id_val = str(payload.get("message_id") or payload.get("internetMessageId") or "").strip()
    in_reply_to_val = str(payload.get("in_reply_to") or "").strip()
    refs_val = str(payload.get("references") or "").strip()

    mb_w_mode = (mb_doc.get("workspace_mode") or "google").strip().lower() or "google"
    try:
        listener = get_reply_listener()
        proc = listener.process_incoming_reply(
            sender_email=sender_em,
            subject=subj_clean,
            body=raw_body,
            operator_id=mb_op or mb_tid,
            in_reply_to=in_reply_to_val,
            references=refs_val,
            message_id=msg_id_val,
            owner_username=mb_owner,
            require_lead_match=False,
            tenant_id=mb_tid or mb_op,
            default_workspace_mode=mb_w_mode,
            received_at=received_iso,
            mailbox_id=resolved_mb_id,
        )
    except Exception as _proc_err:
        logger.error(
            f"[INBOUND_WEBHOOK] Processing failure for mailbox_id='{resolved_mb_id}' sender='{sender_em}': {_proc_err}",
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail=f"Failed to process inbound reply: {_proc_err}")

    try:
        get_mongo_engine().log_audit_event(
            action="INBOUND_WEBHOOK_REPLY",
            operator_id=mb_op or mb_tid,
            owner_username=mb_owner,
            detail=f"Inbound webhook reply ({parse_mode}) from {sender_em} -> mailbox {resolved_mb_id} ({proc.get('classification')})",
            tenant_id=mb_tid or mb_op,
        )
    except Exception:
        pass

    logger.info(
        f"[INBOUND_WEBHOOK] ✓ Saved reply_id={proc.get('reply_id')} mailbox={resolved_mb_id} "
        f"from={sender_em} mode={mb_w_mode} class={proc.get('classification')} parse_mode={parse_mode}"
    )

    return {
        "success": True,
        "status": "saved",
        "mailbox_id": resolved_mb_id,
        "user_id": mb_op or mb_tid,
        "workspace_mode": proc.get("workspace_mode") or mb_w_mode,
        "sender_email": sender_em,
        "subject": subj_clean,
        "received_at": proc.get("received_at") or received_iso,
        "reply_id": proc.get("reply_id"),
        "matched_queue_id": proc.get("matched_queue_id"),
        "matched_lead_id": proc.get("matched_lead_id"),
        "classification": proc.get("classification"),
        "is_hot_lead": bool(proc.get("is_hot_lead")),
        "parse_mode": parse_mode,
        "persisted_in_mongodb": bool(proc.get("persisted_in_mongodb", True)),
    }


@router.post("/replies/simulate")
def simulate_inbound_reply(req: SimulateReplyRequest, current_user: Dict[str, Any] = Depends(get_current_user)):
    """
    Test/Simulation endpoint:
    Processes an inbound email, triggers reply classification,
    and runs bounce suppression or hot lead alerts.
    """
    listener = get_reply_listener()
    target_op = current_user["id"]
    owner_u = (current_user.get("username") or "").strip().lower()
    return listener.process_incoming_reply(
        sender_email=req.sender_email,
        subject=req.subject,
        body=req.body,
        company_name=req.company_name,
        operator_id=target_op,
        owner_username=owner_u
    )


@router.post("/outreach/sync-replies")
def sync_inbound_replies(
    workspace_mode: Optional[str] = Query(None),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """
    Synchronizes inbound replies across all active mailboxes in the target workspace mode
    (Google IMAP/Webhook, Microsoft 365 Inbound Pull/Push Bridge/Graph/IMAP, Custom SMTP/Bridge),
    matching replies against dispatched leads cleanly inside MongoDB.
    """
    enforce_active_plan(current_user)
    listener = get_reply_listener()
    target_op = current_user["id"]
    owner_u = (current_user.get("username") or "").strip().lower()
    is_admin = current_user.get("role") == "admin"
    tenant_id = (current_user.get("tenant_id") or target_op or "").strip()
    res = listener.poll_enrolled_inboxes(
        operator_id=target_op,
        owner_username=owner_u,
        is_admin=is_admin,
        tenant_id=tenant_id,
        workspace_mode=workspace_mode,
    )
    new_count = res.get("new_replies_count", 0)
    bridge_notes = res.get("bridge_notes", []) or []
    try:
        get_mongo_engine().log_audit_event(
            action="SYNC_REPLIES",
            operator_id=target_op,
            owner_username=owner_u,
            detail=f"Reply sync ({workspace_mode or 'all'}): new={new_count}, processed={res.get('processed_count', 0)}",
            tenant_id=tenant_id,
        )
    except Exception:
        pass
    errs = res.get("errors", [])
    note_suffix = f" ({bridge_notes[0]})" if bridge_notes else ""
    return {
        "success": len(errs) == 0,
        "new_replies_count": new_count,
        "processed_count": res.get("processed_count", 0),
        "bridge_notes": bridge_notes,
        "errors": errs,
        "message": (
            f"Sync complete: {new_count} new replies detected.{note_suffix}"
            if not errs
            else f"Sync finished with {len(errs)} mailbox warning(s): {errs[0]}"
        ),
    }


@router.post("/inbox/poll")
def poll_imap_inboxes(current_user: Dict[str, Any] = Depends(get_current_user)):
    """
    Background polling service:
    Monitors enrolled IMAP inboxes for bounces and responses.
    """
    listener = get_reply_listener()
    target_op = current_user["id"]
    owner_u = (current_user.get("username") or "").strip().lower()
    is_admin = current_user.get("role") == "admin"
    tenant_id = (current_user.get("tenant_id") or target_op or "").strip()
    return listener.poll_enrolled_inboxes(
        operator_id=target_op,
        owner_username=owner_u,
        is_admin=is_admin,
        tenant_id=tenant_id,
    )


# -------------------------------------------------------------
# 11. DELIVERABILITY ANALYTICS DASHBOARD
# -------------------------------------------------------------
@router.get("/analytics/deliverability")
def get_deliverability_analytics(
    operator_id: Optional[str] = None,
    workspace_mode: Optional[str] = Query(None),
    current_user: Dict[str, Any] = Depends(get_current_user)
):
    """
    Visual metric indicators tracking:
    Open Rates %, Bounce Rates %, Conversion Rates %, Sent, Delivered, and Suppressed.
    Strictly scoped per user workspace & workspace_mode and backed by live MongoDB.
    """
    op_id = current_user["id"]
    owner_u = (current_user.get("username") or "").strip().lower()
    is_admin = current_user.get("role") == "admin"

    # Enforce strict isolation: non-admin operators can never inspect another operator's analytics
    effective_op_id = (operator_id if is_admin else op_id) or op_id
    effective_owner = (operator_id.lower() if is_admin and operator_id else owner_u) or owner_u

    # 1. Attempt live MongoDB aggregation first
    mongo_sent = mongo_opened = mongo_bounced = mongo_replied = mongo_hot = mongo_queued = mongo_suppressed = 0
    live_mongo_active = False
    try:
        mongo = get_mongo_engine()
        if mongo and mongo.db is not None:
            from database.mongo_engine import build_mode_filter
            m_filter: Dict[str, Any] = mongo.build_scope_filter(
                current_user=current_user,
                operator_id=operator_id if is_admin else None
            )
            mf = build_mode_filter(workspace_mode)
            if mf:
                m_filter = {"$and": [m_filter, mf]} if m_filter else mf

            def _scoped(extra: Dict[str, Any]) -> Dict[str, Any]:
                return {"$and": [m_filter, extra]} if m_filter else extra

            mongo_sent = mongo.db.outreach.count_documents(_scoped({
                "status": {"$in": ["SENT", "DISPATCHED", "sent", "dispatched", "REPLIED", "replied", "HOT_LEAD", "hot_lead", "CLOSED", "closed"]},
                "$or": [{"dispatched_at": {"$ne": None}}, {"sent_at": {"$ne": None}}],
            }))
            mongo_opened = mongo.db.outreach.count_documents(_scoped({"opened_at": {"$ne": None}}))
            mongo_bounced = mongo.db.outreach.count_documents(_scoped({
                "status": {"$in": ["BOUNCED", "bounced"]},
                "delivery_outcome": {"$ne": "confirmed"},
            }))
            queue_replied = mongo.db.outreach.count_documents(_scoped({"status": {"$in": ["REPLIED", "HOT_LEAD", "CLOSED", "replied", "hot_lead", "closed"]}}))
            inbox_replied = len([v for v in mongo.db.inbox_replies.distinct("lead_id", m_filter) if v]) if "inbox_replies" in mongo.db.list_collection_names() else 0
            mongo_replied = max(queue_replied, inbox_replied)

            queue_hot = mongo.db.outreach.count_documents(_scoped({"status": {"$in": ["HOT_LEAD", "hot_lead"]}}))
            inbox_hot = len([
                v for v in mongo.db.inbox_replies.distinct(
                    "lead_id",
                    _scoped({"is_hot_lead": 1, "status": {"$nin": ["RESOLVED", "resolved", "CLOSED", "closed", "CONVERTED", "converted"]}})
                ) if v
            ]) if "inbox_replies" in mongo.db.list_collection_names() else 0
            mongo_hot = max(queue_hot, inbox_hot)

            mongo_queued = mongo.db.outreach.count_documents(_scoped({"status": "PENDING_APPROVAL"}))
            mongo_suppressed = mongo.db.leads.count_documents(_scoped({"unsubscribed": True}))
            live_mongo_active = mongo.is_live_mongo()
    except Exception as ex:
        logger.warning(f"[ANALYTICS] MongoDB deliverability query notice: {ex}")

    # Sync unified global daily quotas & rotator send telemetry across all modes
    _uid_q = effective_op_id or op_id
    _quota_prof = get_user_manager().get_user_profile(_uid_q) or {}
    _global_scrape_used = int(_quota_prof.get("daily_scrapes_today", 0) or 0)
    _global_scrape_lim = int(_quota_prof.get("daily_scrape_quota", 5000 if is_admin else 200) or 200)
    _global_send_used = int(_quota_prof.get("daily_sends_today", 0) or 0)
    _global_send_lim = int(_quota_prof.get("daily_send_quota", 1000 if is_admin else 50) or 50)
    _rotator_sent_today = 0
    try:
        _mb_list = get_inbox_rotator().get_all_mailboxes_status(
            operator_id=_uid_q,
            owner_username=effective_owner,
            tenant_id=current_user.get("tenant_id") or _uid_q,
            is_admin=is_admin and not operator_id,
            current_user=current_user,
            workspace_mode=None,
        )
        _rotator_sent_today = sum(int(m.get("sent_today", 0) or 0) for m in _mb_list)
        _global_send_used = max(_global_send_used, _rotator_sent_today)
    except Exception:
        pass

    if live_mongo_active:
        delivered = max(0, mongo_sent - mongo_bounced)
        open_rate = min(100.0, max(0.0, round((min(mongo_opened, delivered) / delivered) * 100.0, 1))) if delivered > 0 else 0.0
        bounce_rate = min(100.0, max(0.0, round((min(mongo_bounced, mongo_sent) / mongo_sent) * 100.0, 1))) if mongo_sent > 0 else 0.0
        conversion_rate = min(100.0, max(0.0, round((min(mongo_replied, delivered) / delivered) * 100.0, 1))) if delivered > 0 else 0.0
        return {
            "total_sent": mongo_sent,
            "total_delivered": delivered,
            "total_opened": mongo_opened,
            "total_bounced": mongo_bounced,
            "total_replied": mongo_replied,
            "total_hot_leads": mongo_hot,
            "total_queued": mongo_queued,
            "total_suppressed": mongo_suppressed,
            "open_rate_percent": open_rate,
            "bounce_rate_percent": bounce_rate,
            "conversion_rate_percent": conversion_rate,
            "rotator_sent_today": _rotator_sent_today,
            "global_daily_scrape_used": _global_scrape_used,
            "global_daily_scrape_limit": _global_scrape_lim,
            "global_daily_send_used": _global_send_used,
            "global_daily_send_limit": _global_send_lim,
        }

    # 2. Local SQLite queries
    db = get_db_engine()
    with db.get_connection() as conn:
        if is_admin and operator_id:
            q_filter = "WHERE (operator_id = ? OR lower(owner_username) = ?)"
            q_params = [operator_id, operator_id.lower()]
        elif is_admin:
            q_filter = "WHERE (lower(owner_username) = ? OR operator_id = ? OR owner_username = '' OR owner_username IS NULL)"
            q_params = [owner_u, op_id]
        else:
            q_filter = "WHERE (lower(owner_username) = ? OR operator_id = ?)"
            q_params = [owner_u, op_id]

        q_filter_sup = q_filter
        q_params_sup = list(q_params)
        if workspace_mode:
            from database.mongo_engine import normalize_workspace_mode
            t_mode = normalize_workspace_mode(workspace_mode)
            if t_mode == "google":
                q_filter = f"{q_filter} AND (workspace_mode IS NULL OR workspace_mode = '' OR lower(workspace_mode) = 'google')"
            else:
                q_filter = f"{q_filter} AND lower(workspace_mode) = ?"
                q_params.append(t_mode)

        sq_sent = conn.execute(f"""
            SELECT count(*) FROM outreach_queue
            {q_filter} AND (
                lower(status) IN ('sent', 'dispatched', 'replied', 'hot_lead', 'closed')
                AND (dispatched_at IS NOT NULL OR sent_at IS NOT NULL)
            )
        """, q_params).fetchone()[0]
        sq_opened = conn.execute(f"SELECT count(*) FROM outreach_queue {q_filter} AND opened_at IS NOT NULL", q_params).fetchone()[0]
        sq_bounced = conn.execute(f"SELECT count(*) FROM outreach_queue {q_filter} AND (status = 'BOUNCED' OR bounced_at IS NOT NULL)", q_params).fetchone()[0]
        
        sq_queue_replied = conn.execute(f"SELECT count(*) FROM outreach_queue {q_filter} AND status IN ('REPLIED', 'HOT_LEAD', 'CLOSED')", q_params).fetchone()[0]
        sq_inbox_replied = conn.execute(f"SELECT count(DISTINCT lower(sender_email)) FROM inbox_replies {q_filter}", q_params).fetchone()[0]
        sq_replied = max(sq_queue_replied, sq_inbox_replied)

        sq_queue_hot = conn.execute(f"SELECT count(*) FROM outreach_queue {q_filter} AND status IN ('HOT_LEAD', 'CLOSED')", q_params).fetchone()[0]
        sq_inbox_hot = conn.execute(f"SELECT count(DISTINCT lower(sender_email)) FROM inbox_replies {q_filter} AND is_hot_lead = 1", q_params).fetchone()[0]
        sq_hot = max(sq_queue_hot, sq_inbox_hot)

        sq_queued = conn.execute(f"SELECT count(*) FROM outreach_queue {q_filter} AND status = 'PENDING_APPROVAL'", q_params).fetchone()[0]
        sq_suppressed = conn.execute(f"SELECT count(*) FROM suppressed_entities {q_filter_sup}", q_params_sup).fetchone()[0]

    total_sent = max(mongo_sent, sq_sent)
    total_opened = max(mongo_opened, sq_opened)
    total_bounced = max(mongo_bounced, sq_bounced)
    total_replied = max(mongo_replied, sq_replied)
    total_hot = max(mongo_hot, sq_hot)
    total_queued = max(mongo_queued, sq_queued)
    total_suppressed = max(mongo_suppressed, sq_suppressed)

    delivered = max(0, total_sent - total_bounced)
    open_rate = min(100.0, max(0.0, round((min(total_opened, delivered) / delivered) * 100.0, 1))) if delivered > 0 else 0.0
    bounce_rate = min(100.0, max(0.0, round((min(total_bounced, total_sent) / total_sent) * 100.0, 1))) if total_sent > 0 else 0.0
    conversion_rate = min(100.0, max(0.0, round((min(total_replied, delivered) / delivered) * 100.0, 1))) if delivered > 0 else 0.0

    return {
        "total_sent": total_sent,
        "total_delivered": delivered,
        "total_opened": total_opened,
        "total_bounced": total_bounced,
        "total_replied": total_replied,
        "total_hot_leads": total_hot,
        "total_queued": total_queued,
        "total_suppressed": total_suppressed,
        "open_rate_percent": open_rate,
        "bounce_rate_percent": bounce_rate,
        "conversion_rate_percent": conversion_rate,
        "rotator_sent_today": _rotator_sent_today,
        "global_daily_scrape_used": _global_scrape_used,
        "global_daily_scrape_limit": _global_scrape_lim,
        "global_daily_send_used": _global_send_used,
        "global_daily_send_limit": _global_send_lim,
    }


@router.get("/track/open/{queue_id}.png")
def track_email_open(queue_id: str):
    """Tracking pixel endpoint: increments open metrics upon receipt rendering."""
    _opened_now = datetime.now(timezone.utc).isoformat()
    db = get_db_engine()
    with db.get_connection() as conn:
        conn.execute("UPDATE outreach_queue SET opened_at = CURRENT_TIMESTAMP WHERE id = ? OR tracking_id = ?", (queue_id, queue_id))
        conn.commit()
    # Dual-write opened_at to MongoDB Atlas (durable across container restarts)
    try:
        from database.mongo_engine import get_mongo_engine as _mge_open
        _mo = _mge_open()
        if _mo and _mo.db is not None:
            _mo.db.outreach.update_many(
                {"$or": [{"id": queue_id}, {"queue_id": queue_id}, {"tracking_id": queue_id}]},
                {"$set": {"opened_at": _opened_now}}
            )
    except Exception:
        pass
    transparent_png_bytes = b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82'
    return Response(content=transparent_png_bytes, media_type="image/png")


# -------------------------------------------------------------
# 12. UNSUBSCRIBE / OPT-OUT COMPLIANCE MANAGER
# -------------------------------------------------------------
@router.get("/unsubscribe")
def handle_unsubscribe_link(token: Optional[str] = Query(None), email: Optional[str] = Query(None)):
    """
    CAN-SPAM & GDPR Compliance:
    Suppresses opted-out contact and associated domain from future scraping and outreach.
    """
    clean_email = (email or "").strip().lower()
    if token and not clean_email:
        db = get_db_engine()
        with db.get_connection() as conn:
            row = conn.execute("SELECT recipient FROM outreach_queue WHERE tracking_id = ? OR id = ?", (token, token)).fetchone()
            if row:
                clean_email = row["recipient"].strip().lower()
        # MongoDB fallback when SQLite cache is empty (operators store outreach in MongoDB)
        if not clean_email:
            try:
                from database.mongo_engine import get_mongo_engine as _mge_unsub
                _mu = _mge_unsub()
                if _mu and _mu.db is not None:
                    _udoc = _mu.db.outreach.find_one(
                        {"$or": [{"tracking_id": token}, {"id": token}, {"queue_id": token}]},
                        {"recipient": 1, "recipient_email": 1, "primary_email": 1}
                    )
                    if _udoc:
                        clean_email = (
                            _udoc.get("recipient") or _udoc.get("recipient_email") or _udoc.get("primary_email") or ""
                        ).strip().lower()
            except Exception:
                pass

    if clean_email:
        listener = get_reply_listener()
        domain_part = clean_email.split("@")[-1] if "@" in clean_email else ""
        is_pub = is_public_email_domain(domain_part)

        listener.suppress_entity(clean_email, reason="UNSUBSCRIBE")
        if domain_part and not is_pub:
            listener.suppress_entity(domain_part, reason="UNSUBSCRIBE")

        # Sync unsubscription status to MongoDB
        try:
            from database.mongo_engine import get_mongo_engine
            mongo = get_mongo_engine()
            mongo.set_unsubscribed(clean_email)
            if domain_part and not is_pub:
                mongo.set_unsubscribed(domain_part)
        except Exception as mex:
            logger.warning(f"[UNSUBSCRIBE] MongoDB sync error: {mex}")

        # Add to blacklist_rules for persistent cross-module rejection
        try:
            bl_mgr = get_blacklist_manager()
            bl_mgr.add_rule(clean_email, entity_type="email", reason="Unsubscribed via opt-out link", created_by="UNSUBSCRIBE_HOOK")
            if domain_part and not is_pub:
                bl_mgr.add_rule(domain_part, entity_type="domain", reason="Domain opt-out", created_by="UNSUBSCRIBE_HOOK")
        except Exception as blex:
            logger.warning(f"[UNSUBSCRIBE] Blacklist rule error: {blex}")

        # Update SQLite vault_leads and outreach_queue
        try:
            db = get_db_engine()
            with db.get_connection() as conn:
                if is_pub:
                    conn.execute("""
                        UPDATE outreach_queue
                        SET unsubscribed = 1, status = 'SUPPRESSED', scheduled_for = NULL, bounce_reason = 'Suppressed: UNSUBSCRIBE'
                        WHERE lower(recipient) = ?
                    """, (clean_email,))
                    conn.execute("""
                        UPDATE vault_leads
                        SET unsubscribed = 1
                        WHERE lower(primary_email) = ?
                    """, (clean_email,))
                else:
                    conn.execute("""
                        UPDATE outreach_queue
                        SET unsubscribed = 1, status = 'SUPPRESSED', scheduled_for = NULL, bounce_reason = 'Suppressed: UNSUBSCRIBE'
                        WHERE lower(recipient) = ? OR lower(recipient) LIKE ?
                    """, (clean_email, f"%@{domain_part}"))
                    conn.execute("""
                        UPDATE vault_leads
                        SET unsubscribed = 1
                        WHERE lower(primary_email) = ? OR lower(domain) = ?
                    """, (clean_email, domain_part))
                conn.commit()
        except Exception as sqex:
            logger.warning(f"[UNSUBSCRIBE] SQLite sync error: {sqex}")

    html_content = f"""
    <!DOCTYPE html>
    <html>
    <head><title>Unsubscribe Confirmation</title>
    <style>body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; background: #0d1117; color: #c9d1d9; display: flex; align-items: center; justify-content: center; height: 100vh; margin: 0; }}
    .card {{ background: #161b22; border: 1px solid #30363d; border-radius: 8px; padding: 32px; max-width: 480px; text-align: center; box-shadow: 0 8px 24px rgba(0,0,0,0.5); }}
    h1 {{ color: #58a6ff; font-size: 20px; margin-bottom: 12px; }}
    p {{ font-size: 14px; line-height: 1.6; color: #8b949e; }}
    .badge {{ display: inline-block; background: #238636; color: white; padding: 4px 12px; border-radius: 12px; font-size: 12px; margin-top: 12px; font-weight: 600; }}
    </style></head>
    <body>
    <div class="card">
      <h1>✓ Opt-Out Confirmed</h1>
      <p>The entity <strong>{clean_email or 'specified recipient'}</strong> has been globally suppressed.</p>
      <p>All future automated outreach and data aggregation have been permanently disabled in accordance with CAN-SPAM and GDPR guidelines.</p>
      <div class="badge">Suppressed from Outreach Engine</div>
    </div>
    </body></html>
    """
    return HTMLResponse(content=html_content)


@router.post("/unsubscribe")
def handle_unsubscribe_post(req: UnsubscribeRequest):
    """API endpoint for opt-out suppression."""
    listener = get_reply_listener()
    clean = req.email.strip().lower()
    domain = clean.split("@")[-1] if "@" in clean else ""
    is_pub = is_public_email_domain(domain)

    listener.suppress_entity(clean, reason="UNSUBSCRIBE")
    if domain and not is_pub:
        listener.suppress_entity(domain, reason="UNSUBSCRIBE")

    # Sync unsubscription status to MongoDB
    try:
        from database.mongo_engine import get_mongo_engine
        mongo = get_mongo_engine()
        mongo.set_unsubscribed(clean)
        if domain and not is_pub:
            mongo.set_unsubscribed(domain)
    except Exception as mex:
        logger.warning(f"[UNSUBSCRIBE] MongoDB sync error: {mex}")

    # Add to blacklist_rules for persistent cross-module rejection
    try:
        bl_mgr = get_blacklist_manager()
        bl_mgr.add_rule(clean, entity_type="email", reason="Unsubscribed via POST API", created_by="UNSUBSCRIBE_HOOK")
        if domain and not is_pub:
            bl_mgr.add_rule(domain, entity_type="domain", reason="Domain opt-out", created_by="UNSUBSCRIBE_HOOK")
    except Exception as blex:
        logger.warning(f"[UNSUBSCRIBE] Blacklist rule error: {blex}")

    # Update SQLite vault_leads and outreach_queue
    try:
        db = get_db_engine()
        with db.get_connection() as conn:
            if is_pub:
                conn.execute("""
                    UPDATE outreach_queue
                    SET unsubscribed = 1, status = 'SUPPRESSED', scheduled_for = NULL, bounce_reason = 'Suppressed: UNSUBSCRIBE'
                    WHERE lower(recipient) = ?
                """, (clean,))
                conn.execute("""
                    UPDATE vault_leads
                    SET unsubscribed = 1
                    WHERE lower(primary_email) = ?
                """, (clean,))
            else:
                conn.execute("""
                    UPDATE outreach_queue
                    SET unsubscribed = 1, status = 'SUPPRESSED', scheduled_for = NULL, bounce_reason = 'Suppressed: UNSUBSCRIBE'
                    WHERE lower(recipient) = ? OR lower(recipient) LIKE ?
                """, (clean, f"%@{domain}"))
                conn.execute("""
                    UPDATE vault_leads
                    SET unsubscribed = 1
                    WHERE lower(primary_email) = ? OR lower(domain) = ?
                """, (clean, domain))
            conn.commit()
    except Exception as sqex:
        logger.warning(f"[UNSUBSCRIBE] SQLite sync error: {sqex}")

    return {"success": True, "suppressed_entity": clean, "unsubscribed": True}

    return {"success": True, "suppressed_entity": clean, "unsubscribed": True}


@router.get("/suppressed")
def list_suppressed_entities(current_user: Dict[str, Any] = Depends(get_current_user)):
    """Lists suppressed domains and emails strictly scoped to the current user workspace."""
    listener = get_reply_listener()
    return listener.get_suppressed_entities(
        operator_id=current_user["id"],
        owner_username=(current_user.get("username") or "").strip().lower(),
        tenant_id=current_user.get("tenant_id") or current_user["id"],
        is_admin=(current_user.get("role") == "admin"),
    )


# ---------------------------------------------------------------------------
# Feature 4: Smart fallback synonym and adjacent region maps
# ---------------------------------------------------------------------------
_NICHE_SYNONYMS: Dict[str, List[str]] = {
    "commercial construction": ["building contractor", "general contractor", "civil engineering", "construction firm", "mep contractor"],
    "general contractor": ["commercial construction", "building contractor", "construction management", "design build contractor"],
    "gyms": ["fitness center", "health club", "sports facility", "crossfit gym"],
    "roofing": ["roofing contractor", "roof repair", "flat roofing", "cladding contractor", "waterproofing contractor"],
    "roofing & waterproofing": ["roofing contractor", "commercial roofing", "flat roofing", "waterproofing"],
    "plumbing": ["plumbing contractor", "heating engineer", "drainage contractor", "mechanical contractor", "mep contractor"],
    "plumbing & mechanical": ["plumbing contractor", "mechanical contractor", "hvac contractor", "piping contractor"],
    "electrical": ["electrical contractor", "electrician", "electrical installation", "mep contractor", "EV charger installer"],
    "electrical contractor": ["electrical engineering", "commercial electrician", "power systems contractor", "mep contractor"],
    "hvac": ["commercial hvac", "mechanical contractor", "heating cooling contractor", "mep contractor"],
    "commercial hvac": ["hvac contractor", "mechanical engineering", "air conditioning contractor", "mep contractor"],
    "structural steel": ["steel fabricator", "steel erection", "metal building contractor", "ironworks"],
    "concrete": ["concrete contractor", "concrete & masonry", "foundations contractor", "commercial paving"],
    "concrete & masonry": ["concrete contractor", "masonry contractor", "structural concrete"],
    "fire protection": ["fire sprinkler contractor", "fire alarm systems", "life safety engineering"],
    "excavation": ["excavation & grading", "earthwork contractor", "site preparation", "civil contractor"],
    "drywall": ["drywall & acoustical", "interior systems contractor", "framing & drywall"],
    "commercial estimating": ["preconstruction services", "construction estimating", "general contractor", "subcontractor"],
    "landscaping": ["garden design", "grounds maintenance", "landscaping company", "tree surgery"],
    "cleaning": ["commercial cleaning", "office cleaning", "facilities management", "janitorial services"],
    "accounting": ["chartered accountant", "bookkeeping", "tax advisory", "financial services"],
    "legal": ["law firm", "solicitors", "legal services", "barrister"],
    "marketing": ["digital marketing agency", "SEO agency", "advertising agency", "PR firm"],
    "it services": ["managed IT", "IT support", "cloud services", "cybersecurity"],
    "recruitment": ["staffing agency", "headhunter", "talent acquisition", "HR consulting"],
    "real estate": ["property management", "estate agent", "commercial property", "property developer"],
    "architecture": ["architectural firm", "building design", "interior architecture", "urban planning"],
    "engineering": ["structural engineer", "mechanical engineer", "consulting engineer", "project management"],
    "healthcare": ["medical clinic", "dental practice", "physiotherapy", "healthcare provider"],
    "hospitality": ["hotel management", "catering company", "event venue", "restaurant group"],
    "manufacturing": ["manufacturing firm", "industrial supplier", "precision engineering", "production facility"],
    "logistics": ["freight company", "courier service", "warehousing", "supply chain"],
    "education": ["training provider", "educational institute", "corporate training", "e-learning"],
}

_ADJACENT_REGIONS: Dict[str, List[str]] = {
    "london": ["Manchester", "Birmingham", "Bristol", "Leeds", "Glasgow"],
    "manchester": ["Leeds", "Liverpool", "Sheffield", "Bradford"],
    "birmingham": ["Coventry", "Leicester", "Wolverhampton", "Nottingham"],
    "new york": ["Newark", "Jersey City", "Brooklyn", "Philadelphia"],
    "los angeles": ["San Diego", "Long Beach", "Anaheim", "Riverside"],
    "chicago": ["Evanston", "Aurora", "Naperville", "Milwaukee"],
    "toronto": ["Mississauga", "Brampton", "Markham", "Hamilton"],
    "sydney": ["Melbourne", "Brisbane", "Gold Coast", "Newcastle"],
    "melbourne": ["Sydney", "Geelong", "Ballarat", "Brisbane"],
    "dubai": ["Abu Dhabi", "Sharjah", "Ajman"],
    "madrid": ["Barcelona", "Valencia", "Seville", "Bilbao"],
    "paris": ["Lyon", "Marseille", "Bordeaux", "Toulouse"],
    "berlin": ["Hamburg", "Munich", "Frankfurt", "Cologne"],
    "amsterdam": ["Rotterdam", "Utrecht", "The Hague", "Eindhoven"],
    "singapore": ["Kuala Lumpur", "Jakarta", "Bangkok"],
    "hong kong": ["Shenzhen", "Guangzhou", "Macau"],
    "karachi": ["Lahore", "Islamabad", "Rawalpindi", "Faisalabad"],
    "lahore": ["Karachi", "Islamabad", "Faisalabad", "Multan"],
    "faisalabad": ["Lahore", "Karachi", "Islamabad", "Multan"],
    "islamabad": ["Rawalpindi", "Lahore", "Faisalabad", "Peshawar"],
    "austin": ["Dallas", "Houston", "San Antonio", "New York"],
    "houston": ["Dallas", "Austin", "San Antonio", "Chicago"],
    "dallas": ["Austin", "Houston", "San Antonio", "Denver"],
}

_COUNTRY_DEFAULT_CITIES: Dict[str, List[str]] = {
    "pakistan": ["Lahore", "Karachi", "Islamabad", "Faisalabad", "Multan"],
    "united arab emirates": ["Dubai", "Abu Dhabi", "Sharjah", "Ajman"],
    "uae": ["Dubai", "Abu Dhabi", "Sharjah", "Ajman"],
    "united kingdom": ["London", "Manchester", "Birmingham", "Leeds", "Bristol"],
    "uk": ["London", "Manchester", "Birmingham", "Leeds", "Bristol"],
    "united states": ["New York", "Austin", "Chicago", "Los Angeles", "Houston"],
    "us": ["New York", "Austin", "Chicago", "Los Angeles", "Houston"],
    "usa": ["New York", "Austin", "Chicago", "Los Angeles", "Houston"],
    "germany": ["Berlin", "Munich", "Hamburg", "Frankfurt", "Cologne"],
    "france": ["Paris", "Lyon", "Marseille", "Bordeaux"],
    "spain": ["Madrid", "Barcelona", "Valencia", "Seville"],
    "italy": ["Milan", "Rome", "Turin", "Bologna"],
    "canada": ["Toronto", "Vancouver", "Montreal", "Calgary"],
    "australia": ["Sydney", "Melbourne", "Brisbane", "Perth"],
    "saudi arabia": ["Riyadh", "Jeddah", "Dammam"],
    "singapore": ["Singapore"],
}

_COUNTRY_DEFAULT_REGION: Dict[str, str] = {
    "pakistan": "Asia",
    "united arab emirates": "Middle East",
    "uae": "Middle East",
    "saudi arabia": "Middle East",
    "united kingdom": "Europe",
    "uk": "Europe",
    "germany": "Europe",
    "france": "Europe",
    "spain": "Europe",
    "italy": "Europe",
    "united states": "North America",
    "us": "North America",
    "usa": "North America",
    "canada": "North America",
    "australia": "APAC",
    "singapore": "APAC",
}


def _get_niche_synonyms(niche: str) -> List[str]:
    """Returns synonym keywords for a given niche for smart fallback sourcing."""
    key = niche.strip().lower()
    if key in _NICHE_SYNONYMS:
        return _NICHE_SYNONYMS[key]
    # Partial substring match
    for k, v in _NICHE_SYNONYMS.items():
        if k in key or key in k:
            return v
    return []


def _get_adjacent_regions(city: str, country: str) -> List[str]:
    """Returns adjacent cities/regions for regional fallback sourcing."""
    key = city.strip().lower()
    if key in _ADJACENT_REGIONS:
        return _ADJACENT_REGIONS[key]
    for k, v in _ADJACENT_REGIONS.items():
        if k in key or key in k:
            return v
    try:
        prof = LocalizationEngine.resolve_country_profile(country)
        cities = prof.get("major_cities") if isinstance(prof, dict) else getattr(prof, "major_cities", None)
        if not cities:
            cities = _COUNTRY_DEFAULT_CITIES.get(country.strip().lower(), [])
        other_cities = [c for c in cities if c.lower() != key]
        if other_cities:
            return other_cities
    except Exception:
        pass
    return []


# -------------------------------------------------------------
# 13. LIVE SCRAPE PIPELINE — ASYNC BACKGROUND JOB (ZERO-SEED)
# -------------------------------------------------------------

async def _run_scrape_job(
    job_id: str,
    req: "ScrapeRequest",
    op_id: str,
    owner_username: Optional[str] = None,
    tenant_id: Optional[str] = None,
) -> None:
    """
    Async background worker that runs the full Hunt & Verify pipeline.
    Checks for cancellation between URL scrapes so abort is clean/instant.
    Updates _scrape_jobs registry with live status and final result.
    Dynamically scales discovery queries and concurrent scraping to meet target limit.
    """
    cfg = get_config()
    if not os.environ.get("NEXUS_TEST_MODE"):
        cfg.update({"target_country": req.country, "industry_niche": req.niche})
    db = get_db_engine()
    crypto = get_crypto_vault()
    orchestrator = NexusPulseOrchestrator()
    gate = get_approval_gate()
    blacklist_mgr = get_blacklist_manager()
    reply_listener = get_reply_listener()
    t_id = (tenant_id or op_id or "").strip()

    from database.mongo_engine import normalize_workspace_mode, get_mongo_engine
    mode = normalize_workspace_mode(getattr(req, "workspace_mode", None))
    state_str = (getattr(req, "state", None) or "").strip()
    linkedin_type = (getattr(req, "linkedin_target_type", None) or "company").strip()
    job_title = (getattr(req, "job_title", None) or "").strip()

    country = req.country.strip()
    niche = req.niche.strip()
    country_prof = LocalizationEngine.resolve_country_profile(country)
    prof_cities = (
        country_prof.get("major_cities") if isinstance(country_prof, dict) else getattr(country_prof, "major_cities", None)
    ) or _COUNTRY_DEFAULT_CITIES.get(country.lower(), [])
    prof_region = (
        country_prof.get("region") if isinstance(country_prof, dict) else getattr(country_prof, "region", None)
    ) or _COUNTRY_DEFAULT_REGION.get(country.lower(), "Global")

    city_override = (req.city or "").strip()
    if mode in ("bluebook", "linkedin"):
        # Deduplicate country vs city (prevents "United States, United States")
        if city_override.lower() == country.lower():
            city_override = ""
        if city_override and "," in city_override:
            parts_loc = [p.strip() for p in city_override.split(",") if p.strip()]
            # Remove trailing country token if repeated in city string
            filtered_loc = [p for p in parts_loc if p.lower() != country.lower()]
            city_override = ", ".join(filtered_loc)
    elif not city_override:
        city_override = prof_cities[0] if prof_cities else "Capital"

    region = (getattr(req, "region", None) or "").strip()
    if not region:
        region = prof_region or "Global"

    raw_limit = 20 if req.max_results is None else int(req.max_results)
    limit = max(1, min(raw_limit, 100))
    owner = (owner_username or "").strip().lower()
    op_id = (op_id or "").strip()

    # Enforce global daily scrape quota dynamically across all 3 workspace modes
    try:
        _q_scrape = get_user_manager().check_and_consume_quota(op_id, "scrape", 1, consume=False)
        _rem_scrape = int(_q_scrape.get("remaining", limit))
        if _rem_scrape > 0:
            limit = min(limit, _rem_scrape)
    except PermissionError as _q_err:
        _update_job(job_id, status="ERROR", completed_at=datetime.now(timezone.utc).isoformat(), error=str(_q_err))
        return
    except Exception:
        pass

    logger.info(
        f"[HUNT:{job_id}] Launching scrape pipeline: mode='{mode}', region='{region}', country='{country}', "
        f"city='{city_override}', state='{state_str}', niche='{niche}', limit={limit}, operator='{op_id}', owner='{owner}'"
    )
    print(
        f"[HUNT:{job_id}] ▶ START — mode='{mode}' region='{region}' country='{country}' city='{city_override}' "
        f"niche='{niche}' limit={limit} operator='{op_id}' owner='{owner}'",
        flush=True,
    )

    # ── Pre-load known domains for zero-dup discovery exclusion (scoped strictly to current user) ─────────────
    _existing_domains: set = set()
    try:
        mongo_pre = get_mongo_engine()
        if mode == "google":
            if mongo_pre and mongo_pre.db is not None and mongo_pre.is_live_mongo():
                from database.mongo_engine import build_mode_filter
                m_scope = mongo_pre.build_scope_filter(operator_id=op_id, owner_username=owner)
                mf_pre = build_mode_filter(mode)
                parts_pre: List[Dict[str, Any]] = [{"status": {"$ne": "BOUNCED"}}]
                if m_scope:
                    parts_pre.append(m_scope)
                if mf_pre:
                    parts_pre.append(mf_pre)
                q_cond = {"$and": parts_pre} if len(parts_pre) > 1 else parts_pre[0]
                for doc in mongo_pre.db.outreach.find(q_cond, {"recipient": 1}):
                    rec = (doc.get("recipient") or "").strip().lower()
                    if "@" in rec:
                        _existing_domains.add(rec.split("@")[-1])
            else:
                with db.get_connection() as _pre_conn:
                    if owner:
                        _d_rows = _pre_conn.execute("""
                            SELECT normalized_key FROM dedup_registry
                            WHERE entity_type='domain' AND lower(owner_username) = ?
                        """, (owner,)).fetchall()
                        _existing_domains = {r[0].strip().lower() for r in _d_rows if r[0]}
                    _q_rows = _pre_conn.execute("""
                        SELECT DISTINCT lower(substr(recipient, instr(recipient,'@')+1)) FROM outreach_queue
                        WHERE status != 'BOUNCED' AND (lower(owner_username) = ? OR operator_id = ?)
                    """, (owner, op_id)).fetchall()
                    _existing_domains.update(r[0] for r in _q_rows if r[0])
        logger.info(f"[HUNT:{job_id}] Pre-loaded {len(_existing_domains)} known domains for mode='{mode}' user '{owner}' dedup exclusion.")
    except Exception as _pre_e:
        logger.warning(f"[HUNT:{job_id}] Pre-load dedup error: {_pre_e}")

    def _cancelled() -> bool:
        return _is_job_cancelled(job_id)

    try:
        start_time = time.time()
        timeout_budget = max(240.0, min(600.0, 120.0 + limit * 4.5))

        # Combine explicit seed/target URLs if provided
        initial_seeds = [u.strip() for u in (req.target_urls or []) if u.strip()]
        if hasattr(req, "seed_urls") and req.seed_urls:
            initial_seeds.extend([u.strip() for u in req.seed_urls if u.strip()])

        candidate_domains_queue: List[str] = list(initial_seeds)
        seen_candidate_urls: set = {u.lower() for u in initial_seeds}
        tried_domains: set = set(_existing_domains)

        queries_run = 0
        total_domains_found = len(candidate_domains_queue)
        total_emails_extracted = 0

        fallback_triggered = False
        fallback_source = None

        scraped_leads_summary = []
        verified_leads = []
        rejected_leads = []
        touched_partition_dirs: set = set()

        discovery_agent = SearchDiscoveryAgent(timeout_seconds=max(float(cfg.get("crawler.request_timeout_seconds", 15.0)), 15.0))
        scraper = DeepScraperAgent(timeout_seconds=6.5)

        crawl_concurrency = 10 if mode == "bluebook" else 8
        crawl_sem = asyncio.Semaphore(crawl_concurrency)
        db_lock = asyncio.Lock()
        _mx_cache: Dict[str, Dict[str, Any]] = {}

        # Initialize live non-null progress immediately so /api/scrape/status/{job_id} streams real-time counts from second 0
        _update_job(job_id, progress={
            "phase": "discovering",
            "scraped_raw": 0,
            "filtered_count": 0,
            "clean_count": 0,
            "current_lead_count": 0,
            "target_lead_count": limit,
            "discovered_candidates": total_domains_found,
        })

        # Build progressive query batches per active workspace mode
        if mode == "bluebook":
            _bb_all = SearchDiscoveryAgent.build_bluebook_queries(niche, city_override, state_str or country)
            query_batches = [_bb_all[:4], _bb_all[4:]] if len(_bb_all) > 4 else [_bb_all]
        elif mode == "linkedin":
            loc_parts = []
            for p in (city_override, state_str, country):
                ps = (p or "").strip()
                if ps and ps.lower() not in {x.lower() for x in loc_parts}:
                    if not any(ps.lower() in x.lower() for x in loc_parts):
                        loc_parts.append(ps)
            loc_combo = ", ".join(loc_parts).strip()
            _li_all = SearchDiscoveryAgent.build_linkedin_queries(linkedin_type, job_title, niche, loc_combo)
            query_batches = [_li_all[:3], _li_all[3:]] if len(_li_all) > 3 else [_li_all]
        else:
            query_batches = LocalizationEngine.generate_query_batches(country, city_override, niche, batch_size=3)
            if not query_batches:
                single_queries = LocalizationEngine.generate_localized_queries(country, city_override, niche)
                query_batches = [single_queries] if single_queries else []

        # Prepare fallback sources
        niche_synonyms = _get_niche_synonyms(niche)
        synonym_idx = 0
        if mode == "bluebook":
            _us_state_cities = {
                "alabama": ["Birmingham", "Huntsville", "Mobile", "Montgomery", "Tuscaloosa"],
                "alaska": ["Anchorage", "Fairbanks", "Juneau", "Wasilla"],
                "arizona": ["Phoenix", "Tucson", "Mesa", "Scottsdale", "Chandler"],
                "arkansas": ["Little Rock", "Fayetteville", "Fort Smith", "Springdale", "Bentonville"],
                "california": ["Los Angeles", "San Francisco", "San Diego", "San Jose", "Sacramento", "Oakland", "Irvine"],
                "colorado": ["Denver", "Colorado Springs", "Aurora", "Fort Collins", "Boulder"],
                "connecticut": ["Hartford", "Stamford", "New Haven", "Bridgeport", "Waterbury"],
                "delaware": ["Wilmington", "Dover", "Newark", "Middletown"],
                "florida": ["Miami", "Tampa", "Orlando", "Jacksonville", "Fort Lauderdale", "West Palm Beach"],
                "georgia": ["Atlanta", "Savannah", "Augusta", "Marietta", "Columbus", "Alpharetta"],
                "hawaii": ["Honolulu", "Hilo", "Kailua", "Kapolei"],
                "idaho": ["Boise", "Meridian", "Nampa", "Idaho Falls", "Coeur d'Alene"],
                "illinois": ["Chicago", "Aurora", "Naperville", "Rockford", "Joliet", "Springfield"],
                "indiana": ["Indianapolis", "Fort Wayne", "Evansville", "South Bend", "Carmel"],
                "iowa": ["Des Moines", "Cedar Rapids", "Davenport", "Sioux City", "Iowa City"],
                "kansas": ["Wichita", "Overland Park", "Kansas City", "Topeka", "Olathe"],
                "kentucky": ["Louisville", "Lexington", "Bowling Green", "Owensboro", "Covington"],
                "louisiana": ["New Orleans", "Baton Rouge", "Shreveport", "Lafayette", "Lake Charles"],
                "maine": ["Portland", "Lewiston", "Bangor", "South Portland", "Augusta"],
                "maryland": ["Baltimore", "Rockville", "Columbia", "Silver Spring", "Annapolis"],
                "massachusetts": ["Boston", "Worcester", "Cambridge", "Springfield", "Lowell"],
                "michigan": ["Detroit", "Grand Rapids", "Ann Arbor", "Lansing", "Troy"],
                "minnesota": ["Minneapolis", "Saint Paul", "Rochester", "Duluth", "Bloomington"],
                "mississippi": ["Jackson", "Gulfport", "Southaven", "Biloxi", "Hattiesburg"],
                "missouri": ["Kansas City", "St. Louis", "Springfield", "Columbia", "Independence"],
                "montana": ["Billings", "Missoula", "Great Falls", "Bozeman", "Helena"],
                "nebraska": ["Omaha", "Lincoln", "Bellevue", "Grand Island"],
                "nevada": ["Las Vegas", "Henderson", "Reno", "Sparks", "Carson City"],
                "new hampshire": ["Manchester", "Nashua", "Concord", "Portsmouth"],
                "new jersey": ["Newark", "Jersey City", "Edison", "Trenton", "Princeton", "Hoboken"],
                "new mexico": ["Albuquerque", "Santa Fe", "Las Cruces", "Rio Rancho"],
                "new york": ["New York", "Buffalo", "Rochester", "Albany", "Syracuse", "White Plains"],
                "north carolina": ["Charlotte", "Raleigh", "Durham", "Greensboro", "Winston-Salem"],
                "north dakota": ["Fargo", "Bismarck", "Grand Forks", "Minot"],
                "ohio": ["Columbus", "Cleveland", "Cincinnati", "Toledo", "Akron"],
                "oklahoma": ["Oklahoma City", "Tulsa", "Norman", "Broken Arrow"],
                "oregon": ["Portland", "Eugene", "Salem", "Bend", "Beaverton"],
                "pennsylvania": ["Philadelphia", "Pittsburgh", "Allentown", "Harrisburg", "Lancaster"],
                "rhode island": ["Providence", "Warwick", "Cranston", "Pawtucket"],
                "south carolina": ["Charleston", "Columbia", "Greenville", "Mount Pleasant", "Spartanburg"],
                "south dakota": ["Sioux Falls", "Rapid City", "Aberdeen", "Brookings"],
                "tennessee": ["Nashville", "Memphis", "Knoxville", "Chattanooga", "Franklin"],
                "texas": ["Houston", "Dallas", "Austin", "San Antonio", "Fort Worth", "El Paso", "Plano"],
                "utah": ["Salt Lake City", "Provo", "West Valley City", "Ogden", "Lehi"],
                "vermont": ["Burlington", "South Burlington", "Rutland", "Montpelier"],
                "virginia": ["Richmond", "Virginia Beach", "Arlington", "Norfolk", "Alexandria", "Tysons"],
                "washington": ["Seattle", "Tacoma", "Bellevue", "Spokane", "Vancouver", "Redmond"],
                "west virginia": ["Charleston", "Huntington", "Morgantown", "Parkersburg"],
                "wisconsin": ["Milwaukee", "Madison", "Green Bay", "Kenosha", "Appleton"],
                "wyoming": ["Cheyenne", "Casper", "Laramie", "Gillette", "Jackson"],
            }
            st_cities = list(_us_state_cities.get(state_str.lower(), [
                "Houston", "Dallas", "Austin", "Miami", "Atlanta", "Chicago", "Phoenix", "Los Angeles", "Denver", "Charlotte"
            ]))
            adjacent_cities = [c for c in st_cities if c.lower() != city_override.lower()]
        else:
            adjacent_cities = _get_adjacent_regions(city_override or "Austin", country)
        adj_idx = 0
        broad_fallback_used = False
        bluebook_web_fallback_used = False
        linkedin_people_fallback_used = False
        linkedin_web_fallback_used = False
        google_extended_fallback_used = False

        async def _scrape_candidate(url: str):
            nonlocal total_emails_extracted
            if _cancelled() or len(verified_leads) >= limit:
                return

            clean_url = url.strip()
            if not clean_url:
                return
            domain_part = clean_url.split("/")[2] if "//" in clean_url else clean_url.split("/")[0]
            domain_part = domain_part.replace("www.", "").split(":")[0].lower()
            is_directory_mode = mode in ("bluebook", "linkedin")
            tried_domains.add(clean_url.lower() if is_directory_mode else domain_part)

            if not is_directory_mode:
                is_bl, bl_reason = blacklist_mgr.is_domain_blacklisted(domain_part)
                if is_bl:
                    async with db_lock:
                        rejected_leads.append({"domain": domain_part, "url": clean_url, "reason": "BLACKLIST_BLOCKED", "details": bl_reason})
                    return

                if reply_listener.is_suppressed(domain_part, operator_id=op_id, owner_username=owner):
                    async with db_lock:
                        rejected_leads.append({"domain": domain_part, "url": clean_url, "reason": "SUPPRESSION_BLOCKED", "details": "Domain in suppression list"})
                    return

                try:
                    with db.get_connection() as _dedup_conn:
                        _hist_seen, _hist_reason = is_historically_seen(domain_part, "", _dedup_conn, owner_username=owner, operator_id=op_id, workspace_mode=mode)
                    if _hist_seen:
                        async with db_lock:
                            rejected_leads.append({"domain": domain_part, "url": clean_url, "reason": "HISTORICAL_DUPLICATE", "details": _hist_reason})
                        return
                except Exception as _dedup_err:
                    logger.debug(f"[HUNT:{job_id}] Dedup check error: {_dedup_err}")

            known_meta = None
            if hasattr(discovery_agent, "discovered_metadata"):
                known_meta = (
                    discovery_agent.discovered_metadata.get(clean_url.lower().rstrip("/"))
                    or discovery_agent.discovered_metadata.get(clean_url)
                    or discovery_agent.discovered_metadata.get(domain_part)
                )
            async with crawl_sem:
                if _cancelled() or len(verified_leads) >= limit:
                    return
                _stop_check = lambda: _cancelled() or len(verified_leads) >= limit
                if mode == "google":
                    import inspect as _sc_inspect
                    _sc_sig = _sc_inspect.signature(scraper.scrape_url)
                    _sc_extra = (
                        {"discovery_agent": discovery_agent}
                        if ("discovery_agent" in _sc_sig.parameters or any(p.kind == _sc_inspect.Parameter.VAR_KEYWORD for p in _sc_sig.parameters.values()))
                        else {}
                    )
                    lead = await scraper.scrape_url(
                        url=clean_url,
                        country=country,
                        city=city_override,
                        niche=niche,
                        is_cancelled=_stop_check,
                        known_metadata=known_meta,
                        **_sc_extra,
                    )
                else:
                    lead = await scraper.scrape_mode_candidate(
                        url=clean_url,
                        workspace_mode=mode,
                        discovery_agent=discovery_agent,
                        country=country,
                        city=city_override,
                        niche=niche,
                        is_cancelled=_stop_check,
                        known_metadata=known_meta,
                        linkedin_target_type=linkedin_type,
                    )

            if _cancelled():
                return
            if not lead or not lead.all_emails:
                async with db_lock:
                    rejected_leads.append({"domain": domain_part, "url": clean_url, "reason": "NO_CONTACTS_FOUND"})
                return

            # Pre-verify MX domains in parallel OUTSIDE db_lock (with per-job cache) so worker threads never serialize on DNS
            candidate_emails = [
                em for em in lead.all_emails
                if em.email and not scraper._is_junk_email(em.email)
            ][:3]
            if not candidate_emails:
                async with db_lock:
                    rejected_leads.append({"domain": domain_part, "url": clean_url, "reason": "NO_CONTACTS_FOUND"})
                return

            prechecked_mx: Dict[str, Dict[str, Any]] = {}
            for _cem in candidate_emails:
                if _cancelled() or len(verified_leads) >= limit:
                    break
                _tem = (_cem.email or "").strip().lower()
                if not _tem or "@" not in _tem:
                    continue
                _edom = _tem.split("@")[-1]
                if _edom in _mx_cache:
                    prechecked_mx[_edom] = _mx_cache[_edom]
                else:
                    _mx_r = await asyncio.to_thread(verify_mx_record, _edom, 3)
                    _mx_cache[_edom] = _mx_r
                    prechecked_mx[_edom] = _mx_r

            async with db_lock:
                if _cancelled() or len(verified_leads) >= limit:
                    return

                total_emails_extracted += len(lead.all_emails)
                saved_any_for_company = False

                for scraped_em in candidate_emails:
                    if _cancelled() or len(verified_leads) >= limit:
                        break

                    target_email = (scraped_em.email or "").strip().lower()
                    if not target_email or "@" not in target_email:
                        continue

                    em_domain = target_email.split("@")[-1]
                    mx_result = prechecked_mx.get(em_domain) or _mx_cache.get(em_domain)
                    if mx_result is None:
                        mx_result = await asyncio.to_thread(verify_mx_record, em_domain, 3)
                        _mx_cache[em_domain] = mx_result
                    if _cancelled():
                        break
                    if not mx_result.get("deliverable", True):
                        rejected_leads.append({
                            "domain": domain_part, "email": target_email,
                            "reason": "NO_MX_RECORD", "details": mx_result.get("error", "No MX record")
                        })
                        continue

                    # Check if this specific email is already queued for this user in this workspace_mode
                    with db.get_connection() as _check_c:
                        is_seen_em, _ = is_historically_seen("", target_email, _check_c, owner_username=owner, operator_id=op_id, workspace_mode=mode)
                    if is_seen_em:
                        rejected_leads.append({
                            "domain": domain_part, "email": target_email,
                            "reason": "HISTORICAL_DUPLICATE", "details": "Email already seen in user workspace"
                        })
                        continue

                    # Clone lead specific to this email contact (distinct lead.id per contact)
                    contact_lead = lead.model_copy(deep=True)
                    contact_lead.id = None
                    contact_lead.primary_email = target_email
                    contact_lead.primary_email_tier = scraped_em.tier
                    contact_lead.priority_score = max(scraped_em.priority_score, lead.priority_score)
                    contact_lead.workspace_mode = mode
                    lead_site_url = (contact_lead.website_url or "").strip() or (
                        f"https://{contact_lead.domain}" if contact_lead.domain and contact_lead.domain not in ("gmail.com", "yahoo.com", "hotmail.com", "outlook.com") else clean_url
                    )
                    contact_lead.website_url = lead_site_url
                    lead_phones = getattr(contact_lead, "phone_numbers", None) or []
                    import urllib.parse as _up_sc
                    _raw_ph = (lead_phones[0] if lead_phones else "").strip()
                    lead_phone = _up_sc.unquote(_raw_ph).replace("tel:", "").strip() if _raw_ph else "N/A"
                    if not lead_phone:
                        lead_phone = "N/A"
                    contact_lead.company_name = re.sub(
                        r'^(?:contact\s+us\s*[:\-–—]?\s*|contact\s+)',
                        '',
                        str(contact_lead.company_name or "").strip(),
                        flags=re.IGNORECASE,
                    ).strip() or contact_lead.company_name
                    eff_city_save = (getattr(contact_lead, "target_city", None) or city_override or "").strip()
                    if eff_city_save.lower() == country.lower():
                        eff_city_save = ""

                    pres = await asyncio.to_thread(
                        orchestrator.process_and_preserve_lead,
                        contact_lead,
                        operator_id=op_id,
                        owner_username=owner,
                        dedup_by_email_only=True,
                        defer_export=True,
                        tenant_id=t_id,
                        preverified_mx_ok=True,
                    )
                    if pres.get("partition_dir"):
                        touched_partition_dirs.add(pres["partition_dir"])
                    lead_summary = {
                        "id": pres.get("lead_id") or f"{contact_lead.domain}_{target_email}",
                        "domain": contact_lead.domain,
                        "company_name": contact_lead.company_name,
                        "primary_email": target_email,
                        "website_url": lead_site_url,
                        "phone_number": lead_phone,
                        "workspace_mode": mode,
                        "email_tier": contact_lead.primary_email_tier.value,
                        "quality_tag": contact_lead.quality_tag,
                        "priority_score": contact_lead.priority_score,
                        "tech_stack": contact_lead.tech_stack.raw_technologies
                    }
                    scraped_leads_summary.append(lead_summary)

                    if pres.get("success"):
                        q_res = gate.queue_outreach(
                            lead_id=pres["lead_id"],
                            company_name=pres["company_name"],
                            recipient=target_email,
                            country=country,
                            niche=niche,
                            channel="EMAIL",
                            tech_stack=pres.get("tech_stack"),
                            operator_id=op_id,
                            owner_username=owner,
                            city=eff_city_save,
                            tenant_id=t_id,
                            workspace_mode=mode,
                            website_url=lead_site_url,
                            phone_number=lead_phone,
                        )
                        if q_res.get("queue_id"):
                            verified_leads.append(pres)
                            saved_any_for_company = True
                            print(f"[HUNT:{job_id}] ✓ VERIFIED #{len(verified_leads)}/{limit} [{mode}] — {lead.domain} <{target_email}> ({scraped_em.tier.value})", flush=True)
                            try:
                                _reg_dom = "" if is_directory_mode else lead.domain
                                with db.get_connection() as _reg_conn:
                                    register_domain_seen(_reg_dom, target_email, pres.get("lead_id"), _reg_conn, owner_username=owner, workspace_mode=mode)
                            except Exception:
                                pass
                            if len(verified_leads) >= limit:
                                break
                        else:
                            rejected_leads.append({
                                "domain": lead.domain, "email": target_email,
                                "reason": q_res.get("status", "GATE_REJECTED"),
                                "diagnostic": q_res.get("reason", "Lead blocked by Deduplication Guard"),
                                "status": q_res.get("status", "DUPLICATE")
                            })
                    else:
                        rejected_leads.append({
                            "domain": lead.domain, "email": target_email,
                            "reason": pres.get("reason"), "diagnostic": pres.get("diagnostic"),
                            "status": pres.get("status")
                        })

                if saved_any_for_company and not is_directory_mode:
                    _existing_domains.add(lead.domain.lower())

                _update_job(job_id, progress={
                    "phase": "scraping",
                    "scraped_raw": len(scraped_leads_summary),
                    "filtered_count": len(rejected_leads),
                    "clean_count": len(verified_leads),
                    "current_lead_count": len(verified_leads),
                    "target_lead_count": limit,
                    "discovered_candidates": total_domains_found,
                })

        # Dynamic Target-Scaling Discovery & Parallel Worker-Pool Crawl Loop
        while len(verified_leads) < limit and not _cancelled() and (time.time() - start_time < timeout_budget):
            # Drain candidate queue continuously using bounded workers (no head-of-line stalling)
            if candidate_domains_queue:
                pool_size = min(crawl_concurrency, max(1, len(candidate_domains_queue)))
                print(f"[HUNT:{job_id}] 🕷 SCRAPING queue={len(candidate_domains_queue)} workers={pool_size} | verified={len(verified_leads)}/{limit}", flush=True)

                async def _crawl_worker():
                    while candidate_domains_queue and not _cancelled() and len(verified_leads) < limit and (time.time() - start_time < timeout_budget):
                        u = candidate_domains_queue.pop(0)
                        try:
                            await asyncio.wait_for(_scrape_candidate(u), timeout=26.0)
                        except asyncio.TimeoutError:
                            logger.debug(f"[HUNT:{job_id}] Candidate timeout skipped safely: {u}")
                        except Exception as _w_err:
                            logger.debug(f"[HUNT:{job_id}] Worker candidate skip ({u}): {_w_err}")

                await asyncio.gather(*[_crawl_worker() for _ in range(pool_size)])

                # Log progress audit
                logger.info(
                    f"[HUNT:{job_id}] region='{region}', country='{country}', city='{city_override}', "
                    f"niche='{niche}', queries_run={queries_run}, domains_found={total_domains_found}, "
                    f"emails_extracted={total_emails_extracted}, verified_saved={len(verified_leads)}/{limit}"
                )

                if _cancelled():
                    break
                if len(verified_leads) >= limit:
                    break
                continue

            # Need more candidate domains — fetch next discovery batch
            next_queries: List[str] = []
            discovery_mode_for_batch = mode
            effective_li_type_for_batch = linkedin_type
            if query_batches:
                next_queries = query_batches.pop(0)
            elif synonym_idx < len(niche_synonyms):
                syn_niche = niche_synonyms[synonym_idx]
                synonym_idx += 1
                fallback_triggered = True
                fallback_source = f"niche_synonym:{syn_niche}"
                if mode == "bluebook":
                    syn_batches = [SearchDiscoveryAgent.build_bluebook_queries(syn_niche, city_override, state_str or country)]
                elif mode == "linkedin":
                    loc_combo = " ".join(p for p in (city_override, state_str, country) if p).strip()
                    syn_batches = [SearchDiscoveryAgent.build_linkedin_queries(linkedin_type, job_title, syn_niche, loc_combo)]
                else:
                    syn_batches = LocalizationEngine.generate_query_batches(country, city_override, syn_niche, batch_size=3)
                if syn_batches:
                    next_queries = syn_batches.pop(0)
                    query_batches.extend(syn_batches)
            elif adj_idx < len(adjacent_cities):
                adj_city = adjacent_cities[adj_idx]
                adj_idx += 1
                fallback_triggered = True
                fallback_source = f"adjacent_city:{adj_city}"
                if mode == "bluebook":
                    adj_batches = [SearchDiscoveryAgent.build_bluebook_queries(niche, adj_city, state_str or country)]
                elif mode == "linkedin":
                    loc_combo = " ".join(p for p in (adj_city, state_str, country) if p).strip()
                    adj_batches = [SearchDiscoveryAgent.build_linkedin_queries(linkedin_type, job_title, niche, loc_combo)]
                else:
                    adj_batches = LocalizationEngine.generate_query_batches(country, adj_city, niche, batch_size=3)
                if adj_batches:
                    next_queries = adj_batches.pop(0)
                    query_batches.extend(adj_batches)
            elif not broad_fallback_used:
                broad_fallback_used = True
                fallback_triggered = True
                fallback_source = f"broad_regional:{state_str or country}"
                if mode == "bluebook":
                    next_queries = SearchDiscoveryAgent.build_bluebook_queries(niche, "", state_str or country)
                elif mode == "linkedin":
                    next_queries = SearchDiscoveryAgent.build_linkedin_queries(linkedin_type, job_title, niche, country)
                else:
                    clean_bn = " ".join(re.sub(r'[&"\(\)]+', " ", niche).split())
                    next_queries = [
                        {"query": f"{clean_bn} contractors {country} contact email"},
                        {"query": f"{clean_bn} companies {country} estimating contact"},
                        {"query": f"commercial {clean_bn} {country} official website"},
                    ]
            elif mode == "bluebook" and not bluebook_web_fallback_used:
                bluebook_web_fallback_used = True
                fallback_triggered = True
                fallback_source = f"bluebook_state_trade:{state_str or country}"
                discovery_mode_for_batch = "google"
                clean_bn = " ".join(re.sub(r'[&"\(\)]+', " ", niche).split())
                bb_loc = state_str or country
                next_queries = [
                    {"query": f"{clean_bn} contractors {bb_loc} official website contact"},
                    {"query": f"{clean_bn} subcontractors {bb_loc} estimating email"},
                    {"query": f"commercial {clean_bn} companies {bb_loc} United States contact"},
                    {"query": f"{clean_bn} builders {bb_loc} info email"},
                ]
            elif mode == "linkedin" and not linkedin_people_fallback_used:
                linkedin_people_fallback_used = True
                fallback_triggered = True
                alt_li_type = "people" if linkedin_type.lower() in ("company", "companies", "organization", "business", "agency") else "company"
                effective_li_type_for_batch = alt_li_type
                fallback_source = f"linkedin_cross_type:{alt_li_type}"
                loc_combo = " ".join(p for p in (city_override, state_str, country) if p).strip()
                next_queries = SearchDiscoveryAgent.build_linkedin_queries(alt_li_type, job_title, niche, loc_combo)
            elif mode == "linkedin" and not linkedin_web_fallback_used:
                linkedin_web_fallback_used = True
                fallback_triggered = True
                fallback_source = f"linkedin_b2b_direct:{city_override or state_str or country}"
                discovery_mode_for_batch = "google"
                clean_bn = " ".join(re.sub(r'[&"\(\)]+', " ", niche).split())
                li_loc = " ".join(p for p in (city_override, state_str, country) if p).strip()
                next_queries = [
                    {"query": f"{clean_bn} companies {li_loc} official website contact"},
                    {"query": f"{clean_bn} contractors {li_loc} email"},
                    {"query": f"{clean_bn} firms {country} estimating contact"},
                    {"query": f"commercial {clean_bn} {country} team email"},
                ]
            elif mode == "google" and not google_extended_fallback_used:
                google_extended_fallback_used = True
                fallback_triggered = True
                fallback_source = f"google_extended_national:{country}"
                clean_bn = " ".join(re.sub(r'[&"\(\)]+', " ", niche).split())
                next_queries = [
                    {"query": f"{clean_bn} firms {country} official website email"},
                    {"query": f"{clean_bn} builders {country} estimating contact"},
                    {"query": f"{clean_bn} specialists {country} info sales contact"},
                    {"query": f"{clean_bn} projects {country} company email"},
                ]
            else:
                # All queries and fallbacks exhausted
                logger.info(f"[HUNT:{job_id}] All query tiers exhausted — finishing hunt.")
                break

            if next_queries:
                queries_run += len(next_queries)
                remaining_quota = max(1, limit - len(verified_leads))
                # Credit-safe dynamic wave sizing: never over-discover 100+ domains for small targets (e.g. 1-15),
                # while scaling up cleanly when deeper waves are needed or target > 25 / > 50
                if total_domains_found == 0:
                    wave_lead_target = max(1, min(remaining_quota, 100))
                else:
                    wave_lead_target = min(max(remaining_quota * 2, 5), 100)
                _disc_stop = lambda: _cancelled() or len(verified_leads) >= limit

                def _on_disc_progress(wave_found_count: int):
                    _update_job(job_id, progress={
                        "phase": "discovering",
                        "scraped_raw": max(len(scraped_leads_summary), total_domains_found + int(wave_found_count)),
                        "filtered_count": len(rejected_leads),
                        "clean_count": len(verified_leads),
                        "current_lead_count": len(verified_leads),
                        "target_lead_count": limit,
                        "discovered_candidates": total_domains_found + int(wave_found_count),
                    })

                logger.info(f"[HUNT:{job_id}] Discovering [{mode}/{discovery_mode_for_batch}] with queries: {next_queries[:2]} (wave lead target {wave_lead_target})")
                print(f"[HUNT:{job_id}] 🔍 DISCOVERY [{mode}] queries_run={queries_run} wave_target={wave_lead_target} sample={str(next_queries[0])[:80]}", flush=True)
                try:
                    import inspect as _disc_inspect
                    _disc_sig = _disc_inspect.signature(discovery_agent.discover_candidate_urls)
                    _supports_prog = (
                        "on_progress" in _disc_sig.parameters
                        or any(p.kind == _disc_inspect.Parameter.VAR_KEYWORD for p in _disc_sig.parameters.values())
                    )
                    _prog_kw = {"on_progress": _on_disc_progress} if _supports_prog else {}
                    if discovery_mode_for_batch == "google":
                        discovered = await discovery_agent.discover_candidate_urls(
                            queries=next_queries,
                            limit=wave_lead_target,
                            country=country,
                            city=city_override or state_str,
                            niche=niche,
                            excluded_domains=tried_domains,
                            is_cancelled=_disc_stop,
                            **_prog_kw,
                        )
                    else:
                        discovered = await discovery_agent.discover_candidate_urls(
                            queries=next_queries,
                            limit=wave_lead_target,
                            country=country,
                            city=city_override,
                            niche=niche,
                            excluded_domains=tried_domains,
                            is_cancelled=_disc_stop,
                            workspace_mode=discovery_mode_for_batch,
                            state=state_str,
                            linkedin_target_type=effective_li_type_for_batch,
                            job_title=job_title,
                            **_prog_kw,
                        )
                except (MissingSerperApiKeyError, SerperAPIError) as serper_err:
                    err_msg = str(serper_err).strip() or repr(serper_err)
                    logger.error(f"[HUNT:{job_id}] Serper API discovery error: {err_msg}")
                    print(f"[HUNT:{job_id}] ❌ SERPER ERROR: {err_msg}", flush=True)
                    if verified_leads:
                        # Preserve already verified leads instead of wiping the run into ERROR
                        break
                    err_result = {
                        "status": "ERROR",
                        "target": {"country": country, "niche": niche, "city": city_override, "region": region, "workspace_mode": mode},
                        "scraped_count": len(scraped_leads_summary),
                        "verified_count": len(verified_leads),
                        "leads_preserved_count": len(verified_leads),
                        "leads_rejected_count": len(rejected_leads),
                        "scraped_leads": scraped_leads_summary,
                        "verified_leads": verified_leads,
                        "rejected_leads": rejected_leads,
                        "error": err_msg,
                        "message": f"Serper API Discovery Error: {err_msg}",
                    }
                    _update_job(job_id, status="ERROR", completed_at=datetime.now(timezone.utc).isoformat(), error=err_msg, result=err_result)
                    return
                new_candidates = [u for u in discovered if u.lower() not in seen_candidate_urls]
                for u in new_candidates:
                    seen_candidate_urls.add(u.lower())
                    candidate_domains_queue.append(u)
                total_domains_found += len(new_candidates)
                logger.info(f"[HUNT:{job_id}] Added {len(new_candidates)} fresh candidates (queue size: {len(candidate_domains_queue)})")
                print(f"[HUNT:{job_id}] 📋 CANDIDATES +{len(new_candidates)} new | queue={len(candidate_domains_queue)} | total_found={total_domains_found} | verified={len(verified_leads)}/{limit}", flush=True)

                # If discovery returned 0 candidates on this batch and queue empty, continue to next fallback tier
                _all_tiers_done = (
                    not candidate_domains_queue
                    and not query_batches
                    and synonym_idx >= len(niche_synonyms)
                    and adj_idx >= len(adjacent_cities)
                    and broad_fallback_used
                    and (mode != "bluebook" or bluebook_web_fallback_used)
                    and (mode != "linkedin" or (linkedin_people_fallback_used and linkedin_web_fallback_used))
                    and (mode != "google" or google_extended_fallback_used)
                )
                if _all_tiers_done:
                    break

        # Flush CSV/XLSX partition exports once for all touched partitions
        for _pdir in touched_partition_dirs:
            try:
                await asyncio.to_thread(orchestrator.vault.sync_partition_exports, _pdir)
            except Exception as _exp_err:
                logger.warning(f"[HUNT:{job_id}] Partition spreadsheet sync warning for {_pdir}: {_exp_err}")

        if verified_leads:
            try:
                get_user_manager().check_and_consume_quota(op_id, "scrape", len(verified_leads), consume=True)
            except Exception as _q_err:
                logger.debug(f"[HUNT:{job_id}] Scrape quota consumption notice: {_q_err}")

        if _cancelled():
            logger.info(f"[HUNT:{job_id}] Cancelled by operator — stopping crawl cleanly and preserving {len(verified_leads)} leads.")
            cancelled_result = {
                "status": "CANCELLED",
                "target": {"country": country, "niche": niche, "city": city_override, "region": region, "workspace_mode": mode},
                "scraped_count": len(scraped_leads_summary),
                "verified_count": len(verified_leads),
                "leads_preserved_count": len(verified_leads),
                "leads_rejected_count": len(rejected_leads),
                "scraped_leads": scraped_leads_summary,
                "verified_leads": verified_leads,
                "rejected_leads": rejected_leads,
                "processed_leads": verified_leads,
                "message": f"Hunt stopped by operator. {len(verified_leads)} verified leads preserved in pipeline."
            }
            _update_job(job_id, status="CANCELLED", completed_at=datetime.now(timezone.utc).isoformat(), result=cancelled_result)
            return

        # Final audit logging
        logger.info(
            f"[HUNT:{job_id}] region='{region}', country='{country}', city='{city_override}', "
            f"niche='{niche}', queries_run={queries_run}, domains_found={total_domains_found}, "
            f"emails_extracted={total_emails_extracted}, verified_saved={len(verified_leads)}/{limit}"
        )
        print(
            f"[HUNT:{job_id}] ✅ COMPLETE — queries_run={queries_run} domains_found={total_domains_found} "
            f"emails_extracted={total_emails_extracted} verified={len(verified_leads)}/{limit} "
            f"rejected={len(rejected_leads)} fallback={fallback_triggered}",
            flush=True,
        )

        scraped_raw_count = total_domains_found or len(scraped_leads_summary)
        verified_count = len(verified_leads)
        rejected_count = len(rejected_leads)
        filter_reasons: Dict[str, int] = {}
        for r in rejected_leads:
            reason_key = (r.get("reason") or "UNKNOWN").upper()
            filter_reasons[reason_key] = filter_reasons.get(reason_key, 0) + 1

        blacklisted_count = filter_reasons.get("BLACKLIST_BLOCKED", 0) + filter_reasons.get("SUPPRESSION_BLOCKED", 0)
        duplicate_count = filter_reasons.get("HISTORICAL_DUPLICATE", 0) + filter_reasons.get("GATE_REJECTED", 0) + filter_reasons.get("DUPLICATE", 0)
        no_mx_count = filter_reasons.get("NO_MX_RECORD", 0)
        no_contacts_count = filter_reasons.get("NO_CONTACTS_FOUND", 0)
        hygiene_count = max(0, rejected_count - blacklisted_count - duplicate_count - no_mx_count - no_contacts_count)

        if verified_count > 0:
            msg = f"Hunt & Verify executed for {country} ({niche}). {scraped_raw_count} discovered → {rejected_count} filtered → {verified_count} verified leads queued."
        elif len(scraped_leads_summary) > 0:
            msg = f"Hunt scraped {len(scraped_leads_summary)} candidates, but 0 passed zero-bounce verification."
        else:
            msg = f"Hunt completed. 0 candidates found for {niche} in {city_override}, {country}."

        result = {
            "status": "COMPLETED",
            "target": {"country": country, "niche": niche, "city": city_override, "region": region, "workspace_mode": mode},
            "scraped_count": len(scraped_leads_summary),
            "verified_count": verified_count,
            "leads_preserved_count": verified_count,
            "leads_rejected_count": rejected_count,
            "scraped_leads": scraped_leads_summary,
            "verified_leads": verified_leads,
            "rejected_leads": rejected_leads,
            "processed_leads": verified_leads,
            "filter_breakdown": {
                "scraped_raw": scraped_raw_count,
                "filtered_count": rejected_count,
                "clean_count": verified_count,
                "breakdown": {
                    "blacklisted": blacklisted_count,
                    "duplicate": duplicate_count,
                    "no_mx": no_mx_count,
                    "no_contacts": no_contacts_count,
                    "hygiene_rejected": hygiene_count,
                },
                "fallback_triggered": fallback_triggered,
                "fallback_source": fallback_source,
            },
            "message": msg
        }
        _update_job(job_id, status="COMPLETED", completed_at=datetime.now(timezone.utc).isoformat(), result=result)
        _prune_old_jobs()
        logger.info(f"[HUNT:{job_id}] Completed: verified={verified_count}, filtered={rejected_count}")

    except (MissingSerperApiKeyError, SerperAPIError) as serper_exc:
        err_msg = str(serper_exc)
        logger.error(f"[HUNT:{job_id}] Serper API error: {err_msg}")
        print(f"[HUNT:{job_id}] ❌ SERPER ERROR: {err_msg}", flush=True)
        err_res = {
            "status": "ERROR",
            "target": {"country": country, "niche": niche, "city": city_override, "region": region},
            "scraped_count": 0,
            "verified_count": 0,
            "leads_preserved_count": 0,
            "leads_rejected_count": 0,
            "scraped_leads": [],
            "verified_leads": [],
            "rejected_leads": [],
            "error": err_msg,
            "message": f"Serper API Error: {err_msg}",
        }
        _update_job(job_id, status="ERROR", completed_at=datetime.now(timezone.utc).isoformat(), error=err_msg, result=err_res)
    except Exception as exc:
        logger.error(f"[HUNT:{job_id}] Unhandled error: {exc}", exc_info=True)
        print(f"[HUNT:{job_id}] ❌ EXCEPTION: {exc}", flush=True)
        _update_job(job_id, status="FAILED", completed_at=datetime.now(timezone.utc).isoformat(), error=str(exc))


@router.post("/scrape")
async def launch_scrape_pipeline(
    req: ScrapeRequest,
    background_tasks: BackgroundTasks,
    current_user: Dict[str, Any] = Depends(get_current_user)
):
    """
    Hunt & Verify pipeline — runs as a tracked async background job to prevent Railway 502 timeouts.
    Enforces active trial/plan, Bluebook/LinkedIn mode locks, and persisted daily scrape quota (FIX-QUOTA).
    Zero-Seed Policy: NO fake or synthetic companies are generated.
    """
    mode = enforce_mode_access(current_user, req.workspace_mode)
    req.workspace_mode = mode
    op_id = current_user["id"]
    owner_username = (current_user.get("username") or "").strip().lower()
    tenant_id = current_user.get("tenant_id") or current_user.get("id")
    try:
        get_user_manager().check_and_consume_quota(op_id, "scrape", 1, consume=False)
    except PermissionError as qe:
        raise HTTPException(status_code=429, detail=str(qe))

    job_id = str(uuid.uuid4())
    _register_job(job_id, op_id)
    background_tasks.add_task(_run_scrape_job, job_id, req, op_id, owner_username, tenant_id)
    return {
        "status": "STARTED",
        "job_id": job_id,
        "workspace_mode": mode,
        "message": f"Hunt & Verify ({mode}) pipeline started in background. Poll /api/scrape/status/{job_id} for results.",
        "target": {"country": req.country, "niche": req.niche, "city": req.city or "London", "workspace_mode": mode}
    }


@router.post("/pipeline/run")
def run_full_pipeline_run(sample_targets: Optional[List[Dict[str, str]]] = None, current_user: Dict[str, Any] = Depends(get_current_user)):
    """
    Executes full multi-agent pipeline on provided target definitions.
    Strict Zero-Seed: Returns clean empty result if no targets provided.
    """
    orchestrator = NexusPulseOrchestrator()
    op_id = current_user["id"]
    owner_username = (current_user.get("username") or "").strip().lower()
    tenant_id = current_user.get("tenant_id") or current_user.get("id")
    targets = sample_targets or []

    pipeline_res = orchestrator.execute_targeted_pipeline(sample_targets=targets, operator_id=op_id, owner_username=owner_username, tenant_id=tenant_id)

    # Queue preserved leads into Human Approval Gate
    gate = get_approval_gate()
    queued_in_gate = []
    for lead_info in pipeline_res["processed_leads"]:
        q_item = gate.queue_outreach(
            lead_id=lead_info["lead_id"],
            company_name=lead_info["company_name"],
            recipient=lead_info["primary_email"],
            country=pipeline_res["target"]["country"],
            niche=pipeline_res["target"]["niche"],
            channel="EMAIL",
            tech_stack=lead_info.get("tech_stack"),
            operator_id=op_id,
            owner_username=owner_username,
            tenant_id=tenant_id,
            website_url=lead_info.get("website_url", ""),
            phone_number=lead_info.get("phone_number", "N/A"),
        )
        queued_in_gate.append(q_item)

    pipeline_res["queued_in_approval_gate"] = queued_in_gate
    return pipeline_res


# -------------------------------------------------------------
# SCRAPE JOB STATUS & CANCEL (Background Job Registry)
# -------------------------------------------------------------
@router.get("/scrape/status/{job_id}")
def get_scrape_job_status(job_id: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """Poll the status of a background Hunt & Verify scrape job."""
    job = _get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Scrape job '{job_id}' not found.")
    # Tenant isolation: operators can only see their own jobs
    if current_user.get("role") != "admin" and job.get("operator_id") != current_user["id"]:
        raise HTTPException(status_code=403, detail="Access denied: job belongs to another operator.")
    # Return full result when complete; live progress while running
    response = {
        "job_id": job_id,
        "status": job.get("status"),
        "started_at": job.get("started_at"),
        "completed_at": job.get("completed_at"),
        "cancelled": job.get("cancelled", False),
        "error": job.get("error"),
        "progress": job.get("progress"),
    }
    if job.get("result"):
        response["result"] = job["result"]
        response.update(job["result"])
    return response


@router.post("/scrape/cancel/{job_id}")
def cancel_scrape_job(job_id: str, current_user: Dict[str, Any] = Depends(get_current_user)):
    """Signal a running Hunt & Verify background job to abort cleanly and immediately."""
    job = _get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Scrape job '{job_id}' not found.")
    if current_user.get("role") != "admin" and job.get("operator_id") != current_user["id"]:
        raise HTTPException(status_code=403, detail="Access denied: job belongs to another operator.")
    if job.get("status") not in ("RUNNING",):
        return {"success": False, "message": f"Job is already in '{job.get('status')}' state — nothing to cancel."}

    _update_job(
        job_id,
        cancelled=True,
        status="CANCELLED",
        completed_at=datetime.now(timezone.utc).isoformat(),
    )
    with _scrape_jobs_lock:
        raw_job = _scrape_jobs.get(job_id)
        if raw_job:
            ev = raw_job.get("cancel_event")
            if ev is not None:
                ev.set()

    _prog = job.get("progress") or {}
    _preserved = int(_prog.get("clean_count") or _prog.get("current_lead_count") or 0)
    return {
        "success": True,
        "job_id": job_id,
        "preserved_count": _preserved,
        "clean_count": _preserved,
        "message": f"Cancellation signal sent. Hunt stopped ({_preserved} verified leads preserved).",
    }


# -------------------------------------------------------------
# 14. CONFIG, VAULT, BACKUP & UTILITIES
# -------------------------------------------------------------
@router.get("/config")
def get_runtime_config(current_user: Dict[str, Any] = Depends(get_current_user)):
    cfg = get_config()
    return cfg.as_dict()


@router.post("/config")
def update_runtime_config(req: ConfigUpdateRequest, current_user: Dict[str, Any] = Depends(get_current_user)):
    cfg = get_config()
    updates = {}
    if req.target_country is not None:
        updates["target_country"] = req.target_country
    if req.target_city is not None:
        updates["target_city"] = req.target_city
    if req.industry_niche is not None:
        updates["industry_niche"] = req.industry_niche
    if req.ready_to_send is not None:
        updates["ready_to_send"] = req.ready_to_send
    cfg.update(updates)
    return {"message": "Config updated successfully", "config": cfg.as_dict()}


@router.post("/vault/backup")
def trigger_snapshot_backup(current_user: Dict[str, Any] = Depends(get_current_user)):
    vault = get_vault_manager()
    op_id = current_user["id"]
    owner_u = (current_user.get("username") or "").strip().lower()
    return vault.export_global_snapshot_backups(operator_id=op_id, owner_username=owner_u)


@router.get("/backup")
@router.post("/backup")
@router.get("/backup/download")
@router.post("/backup/download")
@router.get("/leads/export")
@router.post("/leads/export")
@router.get("/export/leads")
@router.post("/export/leads")
@router.get("/reports/export")
@router.post("/reports/export")
def backup_and_download(
    format: Optional[str] = "xlsx",
    workspace_mode: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    operator_id: Optional[str] = Query(None),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """
    Exports live MongoDB leads/pipeline records directly as real .xlsx, .csv, or .json,
    strictly scoped to the active tenant and workspace_mode ('google' | 'bluebook' | 'linkedin').
    """
    import io
    import csv
    import json
    from openpyxl import Workbook
    from database.mongo_engine import get_mongo_engine, normalize_workspace_mode

    is_admin = current_user.get("role") == "admin"
    target_mode = normalize_workspace_mode(workspace_mode) if workspace_mode else None
    items = get_kanban_leads(
        current_user=current_user,
        operator_id=operator_id if is_admin else None,
        workspace_mode=target_mode,
    )
    if status:
        want_st = status.strip().upper()
        items = [it for it in items if str(it.get("status") or "").strip().upper() == want_st]

    export_rows = []
    for it in items:
        rec_email = (it.get("recipient") or it.get("primary_email") or "").strip()
        company = (it.get("company_name") or "").strip() or "N/A"
        site_url = (it.get("website_url") or "").strip()
        if not site_url and "@" in rec_email:
            dom = rec_email.split("@")[-1].strip().lower()
            if dom and dom not in ("gmail.com", "yahoo.com", "hotmail.com", "outlook.com"):
                site_url = f"https://{dom}"
        phone_val = (it.get("phone_number") or "").strip() or "N/A"
        export_rows.append({
            "Email Address": rec_email,
            "Company / Website Name": company,
            "Website URL": site_url or "N/A",
            "Contact / Phone Number": phone_val,
            "Workspace Mode": normalize_workspace_mode(it.get("workspace_mode")),
            "Pipeline Status": str(it.get("status") or "PENDING_APPROVAL").upper(),
            "Country": it.get("target_country") or "",
            "City": it.get("target_city") or it.get("city") or "",
            "Industry / Niche": it.get("industry_niche") or it.get("niche") or "",
            "Quality Tag": it.get("quality_tag") or "",
            "Priority Score": it.get("priority_score") or 0,
            "Created At": str(it.get("created_at") or ""),
        })

    mode_slug = target_mode or "all_modes"
    fmt = (format or "xlsx").lower().strip()
    if fmt in ("xlsx", "excel"):
        wb = Workbook()
        ws = wb.active
        ws.title = f"Leads ({mode_slug})"[:31]
        headers = [
            "Email Address",
            "Company / Website Name",
            "Website URL",
            "Contact / Phone Number",
            "Workspace Mode",
            "Pipeline Status",
            "Country",
            "City",
            "Industry / Niche",
            "Quality Tag",
            "Priority Score",
            "Created At",
        ]
        ws.append(headers)
        for row in export_rows:
            ws.append([row.get(h, "") for h in headers])
        buf = io.BytesIO()
        wb.save(buf)
        filename = f"nexus_pulse_leads_{mode_slug}.xlsx"
        return Response(
            content=buf.getvalue(),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Access-Control-Expose-Headers": "Content-Disposition",
            },
        )
    elif fmt == "csv":
        sbuf = io.StringIO()
        headers = [
            "Email Address",
            "Company / Website Name",
            "Website URL",
            "Contact / Phone Number",
            "Workspace Mode",
            "Pipeline Status",
            "Country",
            "City",
            "Industry / Niche",
            "Quality Tag",
            "Priority Score",
            "Created At",
        ]
        writer = csv.DictWriter(sbuf, fieldnames=headers)
        writer.writeheader()
        for row in export_rows:
            writer.writerow(row)
        filename = f"nexus_pulse_leads_{mode_slug}.csv"
        return Response(
            content=sbuf.getvalue().encode("utf-8"),
            media_type="text/csv",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Access-Control-Expose-Headers": "Content-Disposition",
            },
        )
    else:
        filename = f"nexus_pulse_leads_{mode_slug}.json"
        return Response(
            content=json.dumps({"workspace_mode": mode_slug, "count": len(export_rows), "leads": export_rows}, indent=2).encode("utf-8"),
            media_type="application/json",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Access-Control-Expose-Headers": "Content-Disposition",
            },
        )


@router.post("/leads/verify")
def verify_email_address(req: VerifyEmailRequest, current_user: Dict[str, Any] = Depends(get_current_user)):
    hygiene = get_hygiene_shield()
    return hygiene.validate_lead_email(req.email).model_dump()


@router.post("/followup/scan")
def trigger_followup_scanner(current_user: Dict[str, Any] = Depends(get_current_user)):
    engine = get_followup_engine()
    return engine.scan_and_trigger_due_followups(force_all_pending=True)


@router.post("/outreach/webform/format")
def format_backup_webform(req: WebFormFormatRequest, current_user: Dict[str, Any] = Depends(get_current_user)):
    return BackupWebFormAgent.format_web_form_payload(
        company_name=req.company_name,
        website_url=req.website_url,
        niche=req.niche or "Commercial Contracting",
        country=req.country or "Germany"
    )


@router.post("/operators/log-activity")
def log_operator_activity(req: LogActivityRequest, current_user: Dict[str, Any] = Depends(get_current_user)):
    db = get_db_engine()
    with db.get_connection() as conn:
        conn.execute("""
            INSERT INTO operator_sessions (user_id, username, action, detail, device_id)
            VALUES (?, ?, ?, ?, ?)
        """, (
            current_user.get("id", ""),
            current_user.get("username", "unknown"),
            req.action.upper(),
            req.detail or "",
            current_user.get("device_id", "")
        ))
        conn.commit()
    return {"logged": True}


@router.get("/operators/{user_id}/activity-log")
def get_operator_activity_log(user_id: str, admin_user: Dict[str, Any] = Depends(require_admin)):
    db = get_db_engine()
    with db.get_connection() as conn:
        rows = conn.execute("""
            SELECT id, action, detail, device_id, created_at
            FROM operator_sessions
            WHERE user_id = ?
            ORDER BY created_at DESC
            LIMIT 100
        """, (user_id,)).fetchall()
    return [dict(r) for r in rows]


@router.get("/operators-activity/all")
@router.get("/operators/activity-log/all")
def get_all_activity_logs(admin_user: Dict[str, Any] = Depends(require_admin)):
    """Returns activity audit logs across all operator accounts."""
    db = get_db_engine()
    with db.get_connection() as conn:
        rows = conn.execute("""
            SELECT id, user_id, username, action, detail, device_id, created_at
            FROM operator_sessions
            ORDER BY created_at DESC
            LIMIT 100
        """).fetchall()
    return [dict(r) for r in rows]
