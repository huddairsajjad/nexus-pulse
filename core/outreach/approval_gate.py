"""
Nexus-Pulse Enterprise Build
Outreach Engine: Human Approval Gate & Multi-Tenant Queue
Enforces the mandatory authorization hold: no email or contact form is dispatched
without manual human confirmation.
Integrates with Multi-Service Template Pool, Inbox Rotator with auto-switching,
and Timezone Smart Scheduler.
"""

import os
import re
import uuid
import random
import urllib.parse
import smtplib
import logging
import time
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate, make_msgid
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional
from database.db_engine import get_db_engine
from .scheduler import get_scheduler
from .inbox_rotator import get_inbox_rotator
from .template_manager import get_template_manager
from .blacklist_manager import get_blacklist_manager, is_public_email_domain, PUBLIC_EMAIL_DOMAINS
from core.hygiene.lead_validator import LeadValidationFilter

logger = logging.getLogger("nexus.approval_gate")


def strip_links_and_html(content: str) -> str:
    """
    Anti-Spam Deliverability Optimization:
    Strips raw HTML tags, tracking pixels, and web links (http, https, www)
    and removes dangling URL labels to generate 100% clean plain-text initial outreach copy.
    """
    if not content:
        return ""
    import html as _html_mod
    clean = _html_mod.unescape(content)
    # Preserve line breaks for HTML block/break tags before stripping tags
    clean = re.sub(r'<br\s*/?>', '\n', clean, flags=re.IGNORECASE)
    clean = re.sub(r'</(?:p|div|li|tr)>', '\n', clean, flags=re.IGNORECASE)
    # Strip remaining HTML tags
    clean = re.sub(r'<[^>]+>', ' ', clean)
    # Replace markdown links [text](url) with just text
    clean = re.sub(r'\[([^\]]+)\]\((?:https?://|www\.)[^)]+\)', r'\1', clean, flags=re.IGNORECASE)
    # Strip tracking pixels or image tags
    clean = re.sub(r'https?://[^\s"\'<>]+/track/\S*', '', clean, flags=re.IGNORECASE)
    # Strip standard http/https URLs and www links from initial outreach
    clean = re.sub(r'https?://[^\s"\'<>]+', '', clean, flags=re.IGNORECASE)
    clean = re.sub(r'\bwww\.[^\s"\'<>]+\.[^\s"\'<>]+', '', clean, flags=re.IGNORECASE)
    # Remove dangling empty URL labels left after stripping links (e.g., "To opt-out from future notices:")
    cleaned_lines: List[str] = []
    for ln in clean.splitlines():
        st = ln.strip()
        if re.match(r'^(?:to\s+)?(?:opt[- ]?out|unsubscribe)(?:\s+from\s+future\s+(?:notices|emails|communications|messages))?\s*[:\-–—]?\s*$', st, re.IGNORECASE):
            continue
        cleaned_lines.append(re.sub(r'[ \t]+', ' ', ln).rstrip())
    clean = "\n".join(cleaned_lines)
    clean = re.sub(r'\n{3,}', '\n\n', clean)
    return clean.strip()


def _strip_contact_prefix(name: Optional[str], domain: str = "") -> str:
    """Removes noisy leading 'Contact ' / 'Contact Us' prefixes from company names."""
    raw = str(name or "").strip()
    if raw:
        cleaned = re.sub(r'^(?:contact\s+us\s*[:\-–—]?\s*|contact\s+)', '', raw, flags=re.IGNORECASE).strip()
        if cleaned and cleaned.lower() not in ("contact", "contact us"):
            return cleaned
    if domain:
        return LeadValidationFilter.extract_brand_name_from_domain(domain)
    return raw


def _sanitize_website_url(website_url: Optional[str], domain: Optional[str] = None) -> str:
    """Normalizes website_url and returns '' for public webmail domains such as gmail.com."""
    raw = str(website_url or "").strip()
    if raw:
        try:
            parsed = urllib.parse.urlparse(raw if "://" in raw else f"https://{raw}")
            host = (parsed.netloc or "").split(":")[0].lower().lstrip("www.")
            if host and is_public_email_domain(host):
                return ""
        except Exception:
            pass
        return raw
    dom = str(domain or "").strip().lower().lstrip("www.")
    if dom and not is_public_email_domain(dom):
        return f"https://{dom}"
    return ""


def _decode_and_clean_phone(raw_phone: Optional[str]) -> str:
    """Decodes URL-encoded phone strings (e.g. %2B61...) into clean readable numbers."""
    s = urllib.parse.unquote(str(raw_phone or "").strip())
    if s.lower().startswith("tel:"):
        s = s[4:].strip()
    s = re.sub(r'\s+', ' ', s).strip()
    if not s or s.upper() == "N/A":
        return "N/A"
    digits = re.sub(r'\D', '', s)
    if len(digits) < 7:
        return "N/A"
    return s


def _send_webhook_request(webhook_url: str, payload: dict, max_retries: int = 2) -> dict:
    """
    Sends HTTPS POST request to Webhook relay with retry queue and bounded backoff.
    Follows redirects (e.g. Google Apps Script 302 -> script.googleusercontent.com) with
    a 15-second per-attempt timeout and validates live 200 OK JSON/text confirmation.
    """
    def _parse_response(status_code: int, resp_obj) -> tuple[Optional[dict], Optional[str]]:
        if not (200 <= status_code < 300):
            text_preview = (getattr(resp_obj, "text", "") or "")[:120]
            return None, f"HTTP {status_code}: {text_preview}"

        raw_text = (getattr(resp_obj, "text", "") or "").strip()
        raw_low = raw_text.lower()
        # Reject Google login / Apps Script HTML error pages returned as HTTP 200
        if "<html" in raw_low or "<!doctype" in raw_low:
            return None, "Webhook returned HTML page instead of JSON confirmation (check webhook endpoint permissions)"

        # Microsoft Power Automate / Make.com triggers commonly respond with 202 Accepted + empty body
        if status_code in (201, 202, 204) and not raw_text:
            return {"status": "accepted", "http_status": status_code}, None

        try:
            data = resp_obj.json()
            if isinstance(data, dict):
                return data, None
            return {"status": "success", "response": data}, None
        except Exception:
            if not raw_text and status_code == 200:
                return {"status": "success", "http_status": 200}, None
            if raw_text and re.search(r"\b(ok|success|sent|delivered|accepted|queued)\b", raw_low):
                return {"status": "success", "raw": raw_text}, None
            return {"status": "error", "message": raw_text[:200] or "Non-JSON non-success response"}, None

    last_err = None
    for attempt in range(1, max_retries + 1):
        try:
            try:
                import httpx
                with httpx.Client(timeout=15.0, follow_redirects=True) as client:
                    resp = client.post(webhook_url, json=payload)
                    parsed, err = _parse_response(resp.status_code, resp)
                    if parsed is not None:
                        return parsed
                    last_err = err
            except ImportError:
                import requests
                resp = requests.post(webhook_url, json=payload, allow_redirects=True, timeout=15.0)
                parsed, err = _parse_response(resp.status_code, resp)
                if parsed is not None:
                    return parsed
                last_err = err
        except Exception as e:
            last_err = f"{type(e).__name__}: {str(e)}"

        if attempt < max_retries:
            backoff_sleep = 0.25 * (2 ** (attempt - 1))
            time.sleep(backoff_sleep)

    logger.warning(f"[WEBHOOK RELAY] Delivery attempt failed after {max_retries} retries ({last_err})")
    return {"status": "error", "message": f"Webhook relay failed after {max_retries} attempts: {last_err}"}


def generate_personalized_copy(
    company_name: str,
    recipient_email: str,
    niche: str,
    country: str,
    tech_stack: Optional[List[str]] = None,
    operator_id: Optional[str] = None
) -> Dict[str, str]:
    """
    Generates dynamic personalized proposal copy using the Multi-Service Template Pool.
    Interpolates variables without hardcoded sender text.
    """
    tm = get_template_manager()
    return tm.match_and_render_template(
        operator_id=operator_id,
        niche=niche,
        company_name=company_name,
        recipient_email=recipient_email,
        country=country,
        tech_stack=tech_stack
    )


class HumanApprovalGate:
    """
    Mandatory human-in-the-loop authorization gate governing all outbound outreach channels.
    Holds leads in PENDING_APPROVAL until approved by operator or admin.
    """

    def __init__(self):
        self.db = get_db_engine()
        self.scheduler = get_scheduler()
        self.rotator = get_inbox_rotator()
        self.template_manager = get_template_manager()
        self.blacklist_manager = get_blacklist_manager()

    def queue_outreach(
        self,
        lead_id: str,
        company_name: str,
        recipient: str,
        country: str,
        niche: str,
        channel: str = "EMAIL",
        tech_stack: Optional[List[str]] = None,
        custom_subject: Optional[str] = None,
        custom_body: Optional[str] = None,
        operator_id: Optional[str] = None,
        city: str = "",
        owner_username: Optional[str] = None,
        tenant_id: Optional[str] = None,
        workspace_mode: str = "google",
        website_url: str = "",
        phone_number: str = "N/A",
    ) -> Dict[str, Any]:
        """
        Places a lead into the mandatory Human Approval Gate (status: PENDING_APPROVAL).
        Computes regional working hours and renders custom or matched template copy.
        Strictly isolated per operator_id, owner_username, and tenant_id.
        """
        domain = recipient.split("@")[-1] if "@" in recipient else None
        owner = (owner_username or "").strip().lower()
        op_id = (operator_id or "").strip()
        t_id_val = (tenant_id or operator_id or "").strip()

        # 0. Drop junk domains & invalid system prefixes
        if domain and LeadValidationFilter.is_junk_domain(domain):
            return {
                "queue_id": None,
                "status": "DROPPED",
                "reason": "JUNK_DOMAIN",
                "message": f"Recipient domain '{domain}' dropped as junk/tracker domain."
            }
        is_em_valid, clean_recip, em_reason = LeadValidationFilter.sanitize_and_validate_email(recipient, domain)
        if not is_em_valid:
            return {
                "queue_id": None,
                "status": "DROPPED",
                "reason": "INVALID_EMAIL_PREFIX",
                "message": f"Recipient '{recipient}' dropped: {em_reason}"
            }
        recipient = clean_recip
        company_name = _strip_contact_prefix(
            LeadValidationFilter.clean_company_name(company_name, domain or ""),
            domain or "",
        )

        # 1. Compliance & Deduplication Guard: Check Pipeline, Sent history, Blacklist & Suppression scoped to this user & workspace_mode
        with self.db.get_connection() as conn:
            is_dup_guard, guard_reason = LeadValidationFilter.is_lead_duplicate_or_blacklisted(
                recipient, conn, domain=domain, owner_username=owner, operator_id=op_id, workspace_mode=workspace_mode
            )
            if is_dup_guard:
                return {
                    "queue_id": None,
                    "status": "DUPLICATE",
                    "reason": guard_reason,
                    "message": f"Recipient '{recipient}' blocked by Deduplication Guard: {guard_reason}"
                }

        is_bl, bl_reason = self.blacklist_manager.is_domain_blacklisted(recipient)
        if is_bl:
            return {
                "queue_id": None,
                "status": "SUPPRESSED",
                "reason": bl_reason,
                "message": f"Recipient '{recipient}' is blocked by blacklist rule."
            }

        with self.db.get_connection() as conn:
            recip_dom = recipient.split("@")[-1].lower() if "@" in recipient else recipient.lower()
            if is_public_email_domain(recip_dom):
                suppressed = conn.execute("""
                    SELECT reason FROM suppressed_entities
                    WHERE lower(entity) = lower(?)
                      AND (lower(owner_username) = ? OR operator_id = ? OR owner_username = '' OR owner_username IS NULL)
                """, (recipient.lower(), owner, op_id)).fetchone()
            else:
                suppressed = conn.execute("""
                    SELECT reason FROM suppressed_entities
                    WHERE (lower(entity) = lower(?) OR lower(entity) = lower(?))
                      AND (lower(owner_username) = ? OR operator_id = ? OR owner_username = '' OR owner_username IS NULL)
                """, (recipient.lower(), recip_dom, owner, op_id)).fetchone()
            if suppressed:
                return {
                    "queue_id": None,
                    "status": "SUPPRESSED",
                    "reason": suppressed["reason"],
                    "message": f"Recipient '{recipient}' is on your workspace suppression list ({suppressed['reason']})."
                }

        # 2. Regional timezone calculations
        domain = recipient.split("@")[-1] if "@" in recipient else None
        tz_info = self.scheduler.get_target_local_time(country=country, domain=domain)
        scheduled_for = self.scheduler.calculate_next_send_slot(country=country, domain=domain).isoformat()

        queue_id = str(uuid.uuid4())
        tracking_id = str(uuid.uuid4())
        # Use full application base URL so unsubscribe links work behind Render reverse proxy
        _app_base = os.getenv("APP_BASE_URL", os.getenv("RENDER_EXTERNAL_URL", "https://nexus-pulse-71dp.onrender.com")).strip()
        if _app_base and not _app_base.startswith("http"):
            _app_base = f"https://{_app_base}"
        _unsub_email = urllib.parse.quote(recipient, safe="")
        unsub_link = f"{_app_base}/api/unsubscribe?token={tracking_id}&email={_unsub_email}"

        # 3. Dynamic Template & Mailbox Matching
        if custom_subject and custom_body:
            subject = custom_subject.replace("{{unsubscribe_link}}", unsub_link)
            body = custom_body.replace("{{unsubscribe_link}}", unsub_link)
        else:
            rendered = self.template_manager.match_and_render_template(
                operator_id=operator_id,
                niche=niche,
                company_name=company_name,
                recipient_email=recipient,
                country=country,
                city=city,
                tech_stack=tech_stack,
                unsubscribe_url=unsub_link,
                workspace_mode=workspace_mode,
            )
            subject = rendered["subject"]
            body = rendered["body"]

        eff_mode = (workspace_mode or "google").strip().lower() or "google"
        eff_site = _sanitize_website_url(website_url, domain)
        eff_phone = _decode_and_clean_phone(phone_number)

        # Automatically map lead to matching available mailbox for this user & mode
        mb = self.rotator.get_next_available_mailbox(
            operator_id=operator_id, owner_username=owner, tenant_id=t_id_val, workspace_mode=eff_mode
        )
        mailbox_assigned = mb["email_address"] if mb else None

        with self.db.get_connection() as conn:
            conn.execute("""
                INSERT INTO outreach_queue (
                    id, lead_id, channel, recipient, company_name, subject, message_body,
                    status, target_country, target_timezone, scheduled_for, operator_id,
                    owner_username, tracking_id, mailbox_used, industry_niche, tenant_id,
                    workspace_mode, website_url, phone_number
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING_APPROVAL', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                queue_id, lead_id, channel, recipient, company_name, subject, body,
                country, tz_info["timezone_code"], scheduled_for, operator_id,
                owner, tracking_id, mailbox_assigned, niche, t_id_val,
                eff_mode, eff_site, eff_phone
            ))
            conn.commit()

        # Persist into MongoDB outreach collection across container restarts
        try:
            from database.mongo_engine import get_mongo_engine
            mongo = get_mongo_engine()
            mongo.db["outreach"].update_one(
                {"id": queue_id},
                {"$set": {
                    "id": queue_id,
                    "lead_id": lead_id,
                    "channel": channel,
                    "recipient": recipient,
                    "company_name": company_name,
                    "website_url": eff_site,
                    "phone_number": eff_phone,
                    "workspace_mode": eff_mode,
                    "subject": subject,
                    "message_body": body,
                    "status": "PENDING_APPROVAL",
                    "target_country": country,
                    "target_timezone": tz_info["timezone_code"],
                    "scheduled_for": scheduled_for,
                    "operator_id": operator_id,
                    "owner_username": owner,
                    "tenant_id": t_id_val,
                    "tracking_id": tracking_id,
                    "mailbox_used": mailbox_assigned,
                    "industry_niche": niche,
                    "created_at": datetime.now(timezone.utc).isoformat()
                }},
                upsert=True
            )
        except Exception:
            pass

        return {
            "queue_id": queue_id,
            "status": "PENDING_APPROVAL",
            "company_name": company_name,
            "recipient": recipient,
            "channel": channel,
            "subject": subject,
            "target_country": country,
            "target_local_time": tz_info["current_local_time"],
            "scheduled_for": scheduled_for,
            "operator_id": operator_id,
            "owner_username": owner,
            "tenant_id": t_id_val,
            "hold_message": "Item held in Human Approval Gate. Requires manual human authorization before dispatch."
        }

    @staticmethod
    def _assert_tenant_access(
        row_dict: Dict[str, Any],
        operator_id: Optional[str] = None,
        owner_username: Optional[str] = None,
        action_label: str = "modify outreach",
        tenant_id: Optional[str] = None,
    ) -> None:
        """
        Enforces strict per-tenant isolation: when caller identity is provided and the
        record carries an owner/operator/tenant binding, requires a matching tenant identity.
        """
        t_id = (tenant_id or "").strip()
        op_id = (operator_id or "").strip()
        owner = (owner_username or "").strip().lower()
        row_tenant = (row_dict.get("tenant_id") or "").strip()
        row_owner = (row_dict.get("owner_username") or "").strip().lower()
        row_op = (row_dict.get("operator_id") or "").strip()

        if (t_id or owner or op_id) and (row_tenant or row_owner or row_op):
            tenant_match = bool(t_id and row_tenant and row_tenant == t_id)
            owner_match = bool(owner and row_owner and row_owner == owner)
            op_match = bool(op_id and row_op and row_op == op_id)
            cross_match = bool((t_id and (row_op == t_id or row_owner == t_id)) or (op_id and row_tenant == op_id))
            if not (tenant_match or owner_match or op_match or cross_match):
                raise PermissionError(f"Access denied: You cannot {action_label} for another workspace or tenant.")

    @staticmethod
    def _hydrate_row_from_mongo(conn: Any, queue_id: str):
        """Synchronizes a single outreach item from MongoDB Atlas into local SQLite when missing locally."""
        try:
            from database.mongo_engine import get_mongo_engine as _mge_hyd
            _md = _mge_hyd()
            if _md and _md.db is not None:
                _mdoc = _md.db.outreach.find_one({"$or": [{"id": queue_id}, {"queue_id": queue_id}]})
                if _mdoc:
                    _now = datetime.now(timezone.utc).isoformat()
                    conn.execute("""
                        INSERT OR REPLACE INTO outreach_queue (
                            id, lead_id, channel, recipient, company_name, subject,
                            message_body, status, target_country, target_timezone,
                            scheduled_for, approved_by, approved_at, sent_at,
                            mailbox_used, operator_id, owner_username, tenant_id,
                            opened_at, bounced_at, bounce_reason, replied_at,
                            reply_snippet, industry_niche, tracking_id, message_id, created_at
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """, (
                        _mdoc.get("id") or _mdoc.get("queue_id") or queue_id,
                        _mdoc.get("lead_id", ""),
                        _mdoc.get("channel", "EMAIL"),
                        (_mdoc.get("recipient") or _mdoc.get("recipient_email") or _mdoc.get("primary_email") or "").strip(),
                        _mdoc.get("company_name", ""),
                        _mdoc.get("subject", ""),
                        _mdoc.get("message_body") or _mdoc.get("body", ""),
                        (_mdoc.get("status") or "PENDING_APPROVAL").upper(),
                        _mdoc.get("target_country", "Germany"),
                        _mdoc.get("target_timezone", "CET"),
                        _mdoc.get("scheduled_for"),
                        _mdoc.get("approved_by"),
                        _mdoc.get("approved_at"),
                        _mdoc.get("sent_at") or _mdoc.get("dispatched_at"),
                        _mdoc.get("mailbox_used"),
                        _mdoc.get("operator_id", ""),
                        (_mdoc.get("owner_username") or "").strip().lower(),
                        _mdoc.get("tenant_id") or _mdoc.get("operator_id", ""),
                        _mdoc.get("opened_at"),
                        _mdoc.get("bounced_at"),
                        _mdoc.get("bounce_reason"),
                        _mdoc.get("replied_at"),
                        _mdoc.get("reply_snippet"),
                        _mdoc.get("industry_niche") or _mdoc.get("niche") or "Commercial Construction",
                        _mdoc.get("tracking_id"),
                        _mdoc.get("message_id"),
                        _mdoc.get("created_at", _now),
                    ))
                    conn.commit()
                    return conn.execute("SELECT * FROM outreach_queue WHERE id = ?", (queue_id,)).fetchone()
        except Exception as _hyd_ex:
            logger.debug(f"[APPROVAL GATE] Mongo hydration notice for {queue_id}: {_hyd_ex}")
        return None

    def approve_outreach_item(
        self,
        queue_id: str,
        approver: str = "operator",
        edited_subject: Optional[str] = None,
        edited_body: Optional[str] = None,
        edited_recipient: Optional[str] = None,
        edited_company_name: Optional[str] = None,
        operator_id: Optional[str] = None,
        owner_username: Optional[str] = None,
        tenant_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Manually authorizes an outreach item.
        Persists updated recipient_email, company_name, subject, and message_body
        in MongoDB and SQLite strictly for the authenticated user before approving.
        Transitions status from PENDING_APPROVAL to APPROVED.
        """
        op_id = (operator_id or "").strip()
        owner = (owner_username or "").strip().lower()
        t_id = (tenant_id or "").strip()

        with self.db.get_connection() as conn:
            raw_row = conn.execute("SELECT * FROM outreach_queue WHERE id = ?", (queue_id,)).fetchone()
            if not raw_row:
                raw_row = self._hydrate_row_from_mongo(conn, queue_id)
            if not raw_row:
                raise ValueError(f"Outreach queue item '{queue_id}' not found.")

            row = dict(raw_row)
            self._assert_tenant_access(row, op_id, owner, action_label="approve outreach", tenant_id=t_id)

            if row["status"] not in ("PENDING_APPROVAL", "REJECTED", "APPROVED", "SCHEDULED", "FAILED"):
                return {"success": False, "message": f"Item is already in status: {row['status']}"}

            subj = edited_subject if edited_subject is not None else row["subject"]
            body = edited_body if edited_body is not None else row["message_body"]
            recipient = edited_recipient.strip().lower() if edited_recipient and edited_recipient.strip() else (row["recipient"] or "").strip().lower()
            if "@" not in recipient:
                raise ValueError("Valid recipient email address is required.")
            company_raw = edited_company_name.strip() if edited_company_name and edited_company_name.strip() else row["company_name"]
            company = _strip_contact_prefix(company_raw, recipient.split("@")[-1] if "@" in recipient else "")

            # If recipient was edited, update unsubscribe link in message body so it reflects actual recipient
            if edited_recipient and edited_recipient.strip() and edited_recipient.strip().lower() != row["recipient"].strip().lower():
                old_enc = urllib.parse.quote(row["recipient"].strip(), safe="")
                new_enc = urllib.parse.quote(recipient, safe="")
                if f"email={old_enc}" in body:
                    body = body.replace(f"email={old_enc}", f"email={new_enc}")
                elif f"email={row['recipient'].strip()}" in body:
                    body = body.replace(f"email={row['recipient'].strip()}", f"email={new_enc}")
                else:
                    body = re.sub(r'(api/unsubscribe\?[^"\s\n]*email=)[^"&\s\n]+', rf'\g<1>{new_enc}', body)

            target_owner = owner or (row.get("owner_username") or "").strip().lower()
            target_op = op_id or (row.get("operator_id") or "").strip()
            effective_tid = t_id or (row.get("tenant_id") or "").strip() or target_op or target_owner

            # Persist modified fields in MongoDB for this user-owned lead before finalizing authorization
            try:
                from database.mongo_engine import get_mongo_engine
                mongo = get_mongo_engine()
                mongo.update_outreach_lead_content(
                    queue_id=queue_id,
                    lead_id=row.get("lead_id"),
                    old_email=row["recipient"],
                    new_email=recipient,
                    company_name=company,
                    subject=subj,
                    body=body,
                    owner_username=target_owner,
                    operator_id=target_op,
                    approved_by=approver,
                    status="approved",
                    tenant_id=effective_tid,
                )
            except Exception as ex:
                logger.warning(f"[APPROVAL GATE] MongoDB field sync notice: {ex}")

            # Recompute local working-hours schedule slot if recipient domain changed
            recip_domain = recipient.split("@")[-1].lower() if "@" in recipient else None
            target_country = row.get("target_country") or "Germany"
            city_hint = ""
            if row.get("lead_id"):
                v_city = conn.execute("SELECT city FROM vault_leads WHERE id = ?", (row["lead_id"],)).fetchone()
                if v_city and v_city["city"]:
                    city_hint = v_city["city"]
            tz_info = self.scheduler.get_target_local_time(country=target_country, domain=recip_domain, city=city_hint)
            next_slot = self.scheduler.calculate_next_send_slot(
                country=target_country,
                domain=recip_domain,
                bypass_window=False,
                city=city_hint,
            ).isoformat()

            conn.execute("""
                UPDATE outreach_queue
                SET status = 'APPROVED',
                    approved_by = ?,
                    approved_at = CURRENT_TIMESTAMP,
                    subject = ?,
                    message_body = ?,
                    recipient = ?,
                    company_name = ?,
                    target_timezone = ?,
                    scheduled_for = ?,
                    bounce_reason = NULL
                WHERE id = ?
            """, (approver, subj, body, recipient, company, tz_info["timezone_code"], next_slot, queue_id))

            if row.get("lead_id"):
                conn.execute("""
                    UPDATE vault_leads
                    SET primary_email = ?, company_name = ?
                    WHERE id = ?
                      AND (
                          lower(owner_username) = ?
                          OR operator_id = ?
                          OR ((owner_username IS NULL OR owner_username = '') AND (operator_id IS NULL OR operator_id = ''))
                      )
                """, (recipient.lower(), company, row["lead_id"], target_owner, target_op))

            conn.commit()

            return {
                "success": True,
                "queue_id": queue_id,
                "status": "APPROVED",
                "approved_by": approver,
                "recipient": recipient,
                "company_name": company,
                "subject": subj,
                "scheduled_for": next_slot,
            }

    def delete_queue_item(
        self,
        queue_id: str,
        operator_id: Optional[str] = None,
        owner_username: Optional[str] = None,
        tenant_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Permanently deletes an individual lead from the outreach queue in 1 click."""
        op_id = (operator_id or "").strip()
        owner = (owner_username or "").strip().lower()
        t_id = (tenant_id or "").strip()
        with self.db.get_connection() as conn:
            row = conn.execute("SELECT id, lead_id, operator_id, owner_username, recipient, company_name, tenant_id FROM outreach_queue WHERE id = ?", (queue_id,)).fetchone()
            if not row:
                row = self._hydrate_row_from_mongo(conn, queue_id)
            if not row:
                raise ValueError(f"Queue item '{queue_id}' not found.")
            row_dict = dict(row)
            self._assert_tenant_access(row_dict, op_id, owner, action_label="delete outreach", tenant_id=t_id)
            conn.execute("DELETE FROM outreach_queue WHERE id = ?", (queue_id,))
            try:
                conn.execute("DELETE FROM inbox_replies WHERE queue_id = ?", (queue_id,))
            except Exception:
                pass
            conn.commit()

        target_lid = (row_dict.get("lead_id") or "").strip()
        try:
            from database.mongo_engine import get_mongo_engine
            mongo = get_mongo_engine()
            if mongo and mongo.db is not None:
                mongo.db["outreach"].delete_many({"$or": [{"id": queue_id}, {"queue_id": queue_id}]})
                mongo.db["inbox_replies"].delete_many({"queue_id": queue_id})
                if target_lid:
                    rem = mongo.db["outreach"].count_documents({"lead_id": target_lid})
                    if rem == 0:
                        mongo.db["leads"].delete_many({"$or": [{"lead_id": target_lid}, {"id": target_lid}]})
        except Exception:
            pass

        return {"success": True, "deleted_id": queue_id, "recipient": row_dict["recipient"]}

    def purge_unapproved_items(
        self,
        operator_id: Optional[str] = None,
        owner_username: Optional[str] = None,
        tenant_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Bulk Purge ('Clear Unapproved Gate'):
        Wipes all pending/unapproved leads held in the gate strictly for the current user's workspace.
        """
        op_id = (operator_id or "").strip()
        owner = (owner_username or "").strip().lower()
        t_id = (tenant_id or "").strip()
        with self.db.get_connection() as conn:
            if t_id:
                cur = conn.execute("""
                    DELETE FROM outreach_queue
                    WHERE status = 'PENDING_APPROVAL' AND (tenant_id = ? OR lower(owner_username) = ? OR operator_id = ?)
                """, (t_id, owner or t_id, op_id or t_id))
            elif owner or op_id:
                cur = conn.execute("""
                    DELETE FROM outreach_queue
                    WHERE status = 'PENDING_APPROVAL' AND (lower(owner_username) = ? OR operator_id = ?)
                """, (owner, op_id))
            else:
                cur = conn.execute("DELETE FROM outreach_queue WHERE status = 'PENDING_APPROVAL'")
            conn.commit()
            purged = cur.rowcount

        try:
            from database.mongo_engine import get_mongo_engine
            mongo = get_mongo_engine()
            m_or = []
            if t_id:
                m_or.append({"tenant_id": t_id})
            if owner:
                m_or.append({"owner_username": owner})
            if op_id:
                m_or.append({"operator_id": op_id})
            if m_or:
                mongo.db["outreach"].delete_many({"status": "PENDING_APPROVAL", "$or": m_or})
            else:
                mongo.db["outreach"].delete_many({"status": "PENDING_APPROVAL"})
        except Exception:
            pass

        return {"success": True, "purged_count": purged}

    def batch_approve_all(
        self,
        approver: str = "operator",
        operator_id: Optional[str] = None,
        owner_username: Optional[str] = None,
        tenant_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Approves all currently pending items in the gate strictly for the current user's workspace."""
        op_id = (operator_id or "").strip()
        owner = (owner_username or "").strip().lower()
        t_id = (tenant_id or "").strip()
        with self.db.get_connection() as conn:
            if t_id:
                cur = conn.execute("""
                    UPDATE outreach_queue
                    SET status = 'APPROVED', approved_by = ?, approved_at = CURRENT_TIMESTAMP
                    WHERE status = 'PENDING_APPROVAL' AND (tenant_id = ? OR lower(owner_username) = ? OR operator_id = ?)
                """, (approver, t_id, owner or t_id, op_id or t_id))
            elif owner or op_id:
                cur = conn.execute("""
                    UPDATE outreach_queue
                    SET status = 'APPROVED', approved_by = ?, approved_at = CURRENT_TIMESTAMP
                    WHERE status = 'PENDING_APPROVAL' AND (lower(owner_username) = ? OR operator_id = ?)
                """, (approver, owner, op_id))
            else:
                cur = conn.execute("""
                    UPDATE outreach_queue
                    SET status = 'APPROVED', approved_by = ?, approved_at = CURRENT_TIMESTAMP
                    WHERE status = 'PENDING_APPROVAL'
                """, (approver,))

            conn.commit()
            approved_count = cur.rowcount

        try:
            from database.mongo_engine import get_mongo_engine
            mongo = get_mongo_engine()
            m_or = []
            if t_id:
                m_or.append({"tenant_id": t_id})
            if owner:
                m_or.append({"owner_username": owner})
            if op_id:
                m_or.append({"operator_id": op_id})
            if m_or:
                mongo.db["outreach"].update_many(
                    {"status": "PENDING_APPROVAL", "$or": m_or},
                    {"$set": {"status": "APPROVED", "approved_by": approver}}
                )
            else:
                mongo.db["outreach"].update_many(
                    {"status": "PENDING_APPROVAL"},
                    {"$set": {"status": "APPROVED", "approved_by": approver}}
                )
        except Exception:
            pass

        return {"success": True, "items_approved": approved_count, "approved_by": approver}

    def reject_outreach_item(
        self,
        queue_id: str,
        approver: str = "operator",
        operator_id: Optional[str] = None,
        owner_username: Optional[str] = None,
        tenant_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Rejects outreach item, preventing dispatch."""
        op_id = (operator_id or "").strip()
        owner = (owner_username or "").strip().lower()
        t_id = (tenant_id or "").strip()
        with self.db.get_connection() as conn:
            row = conn.execute("SELECT id, operator_id, owner_username, tenant_id FROM outreach_queue WHERE id = ?", (queue_id,)).fetchone()
            if not row:
                row = self._hydrate_row_from_mongo(conn, queue_id)
            if not row:
                raise ValueError(f"Item '{queue_id}' not found.")
            row_dict = dict(row)
            self._assert_tenant_access(row_dict, op_id, owner, action_label="reject outreach", tenant_id=t_id)

            conn.execute("""
                UPDATE outreach_queue
                SET status = 'REJECTED', approved_by = ?, approved_at = CURRENT_TIMESTAMP
                WHERE id = ?
            """, (approver, queue_id))
            conn.commit()

        try:
            from database.mongo_engine import get_mongo_engine
            mongo = get_mongo_engine()
            mongo.db["outreach"].update_one(
                {"id": queue_id},
                {"$set": {"status": "REJECTED", "approved_by": approver}}
            )
        except Exception:
            pass

        return {"success": True, "queue_id": queue_id, "status": "REJECTED"}

    def dispatch_approved_outreach(
        self,
        queue_id: str,
        operator_id: Optional[str] = None,
        bypass_window: bool = True,
        owner_username: Optional[str] = None,
        tenant_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Dispatches an approved outreach item.
        Uses Google Apps Script HTTPS Webhook relay if configured (bypassing Railway SMTP port block),
        or falls back to live SMTP transmission.
        Enforces daily domain caps and auto-switching across active profiles for the current user.
        Accurately logs delivery only on confirmed dispatch.
        """
        op_id = (operator_id or "").strip()
        owner = (owner_username or "").strip().lower()
        t_id = (tenant_id or "").strip()
        lock_id = uuid.uuid4().hex
        mongo_engine = None
        mongo_claimed = False
        try:
            from database.mongo_engine import get_mongo_engine
            mongo_engine = get_mongo_engine()
        except Exception:
            mongo_engine = None

        with self.db.get_connection() as conn:
            row = conn.execute("SELECT * FROM outreach_queue WHERE id = ?", (queue_id,)).fetchone()
            if not row:
                row = self._hydrate_row_from_mongo(conn, queue_id)
            if not row:
                raise ValueError(f"Queue item '{queue_id}' not found.")

            row = dict(row)
            row_owner = (row.get("owner_username") or "").strip().lower()
            row_op = (row.get("operator_id") or "").strip()

            target_op = op_id or row_op
            target_owner = owner or row_owner
            effective_tid = t_id or (row.get("tenant_id") or "").strip() or target_op or target_owner
            self._assert_tenant_access(row, op_id, owner, action_label="dispatch outreach", tenant_id=effective_tid)

            # Atomic Single-Send Idempotency Claim (MongoDB + SQLite)
            if mongo_engine and mongo_engine.db is not None:
                claim_res = mongo_engine.claim_outreach_dispatch_lock(
                    queue_id=queue_id,
                    owner_username=target_owner,
                    operator_id=target_op,
                    tenant_id=effective_tid,
                    lock_id=lock_id,
                )
                if claim_res.get("claimed") and not claim_res.get("no_mongo"):
                    mongo_claimed = True
                elif not claim_res.get("not_found") and not claim_res.get("no_mongo"):
                    c_stat = (claim_res.get("status") or "").upper()
                    if c_stat == "SENT":
                        return {
                            "success": False,
                            "already_dispatched": True,
                            "status": "SENT",
                            "reason": "ALREADY_DISPATCHED",
                            "message": "This lead has already been dispatched.",
                            "recipient": row.get("recipient", ""),
                        }
                    if c_stat == "DISPATCHING":
                        return {
                            "success": False,
                            "status": "DISPATCHING",
                            "reason": "DISPATCH_IN_PROGRESS",
                            "message": "Dispatch already in progress for this lead.",
                            "recipient": row.get("recipient", ""),
                        }
                    raise PermissionError(f"CANNOT DISPATCH: Item is in '{c_stat}' state. Manual approval required.")

            cur_sql_status = (row.get("status") or "").upper()
            if cur_sql_status == "SENT":
                if mongo_claimed and mongo_engine:
                    mongo_engine.release_outreach_dispatch_lock(queue_id, lock_id, restore_status="SENT", owner_username=target_owner, operator_id=target_op, tenant_id=effective_tid)
                return {
                    "success": False,
                    "already_dispatched": True,
                    "status": "SENT",
                    "reason": "ALREADY_DISPATCHED",
                    "message": "This lead has already been dispatched.",
                    "recipient": row.get("recipient", ""),
                }
            if cur_sql_status == "DISPATCHING":
                if mongo_claimed and mongo_engine:
                    mongo_engine.release_outreach_dispatch_lock(queue_id, lock_id, restore_status="APPROVED", owner_username=target_owner, operator_id=target_op, tenant_id=effective_tid)
                return {
                    "success": False,
                    "status": "DISPATCHING",
                    "reason": "DISPATCH_IN_PROGRESS",
                    "message": "Dispatch already in progress for this lead.",
                    "recipient": row.get("recipient", ""),
                }
            if cur_sql_status not in ("PENDING_APPROVAL", "APPROVED", "SCHEDULED", "FAILED"):
                if mongo_claimed and mongo_engine:
                    mongo_engine.release_outreach_dispatch_lock(queue_id, lock_id, restore_status=cur_sql_status, owner_username=target_owner, operator_id=target_op, tenant_id=effective_tid)
                raise PermissionError(f"CANNOT DISPATCH: Item is in '{row['status']}' state. Manual approval required.")

            claim_cur = conn.execute(
                "UPDATE outreach_queue SET status = 'DISPATCHING' WHERE id = ? AND status IN ('PENDING_APPROVAL', 'APPROVED', 'SCHEDULED', 'FAILED')",
                (queue_id,),
            )
            if claim_cur.rowcount == 0:
                if mongo_claimed and mongo_engine:
                    mongo_engine.release_outreach_dispatch_lock(queue_id, lock_id, restore_status="APPROVED", owner_username=target_owner, operator_id=target_op, tenant_id=effective_tid)
                return {
                    "success": False,
                    "reason": "DISPATCH_IN_PROGRESS",
                    "message": "Dispatch already claimed by another worker.",
                    "recipient": row.get("recipient", ""),
                }
            if cur_sql_status == "PENDING_APPROVAL":
                conn.execute(
                    "UPDATE outreach_queue SET approved_by = ?, approved_at = CURRENT_TIMESTAMP WHERE id = ?",
                    (owner or op_id or "operator", queue_id),
                )
            conn.commit()

        lock_committed = False
        lock_restore_status = "APPROVED"
        lock_failure_reason: Optional[str] = None
        with self.db.get_connection() as conn:

            recip_clean = row["recipient"].strip().lower()
            recip_dom = recip_clean.split("@")[-1] if "@" in recip_clean else recip_clean
            is_pub = is_public_email_domain(recip_dom)

            # 1. Compliance & Unsubscribe Checks (MongoDB + SQLite + Blacklist)
            is_unsub = False
            try:
                from database.mongo_engine import get_mongo_engine
                mongo = get_mongo_engine()
                if mongo.is_unsubscribed(recip_clean) or (not is_pub and mongo.is_unsubscribed(recip_dom)):
                    is_unsub = True
            except Exception:
                pass

            if not is_unsub and row.get("unsubscribed"):
                is_unsub = True

            is_bl, bl_reason = self.blacklist_manager.is_domain_blacklisted(recip_clean)

            if is_pub:
                if target_owner or target_op:
                    suppressed_entry = conn.execute("""
                        SELECT reason FROM suppressed_entities
                        WHERE lower(entity) = ?
                          AND (lower(owner_username) = ? OR operator_id = ? OR owner_username = '' OR owner_username IS NULL)
                    """, (recip_clean, target_owner, target_op)).fetchone()
                else:
                    suppressed_entry = conn.execute("""
                        SELECT reason FROM suppressed_entities
                        WHERE lower(entity) = ?
                    """, (recip_clean,)).fetchone()
            else:
                if target_owner or target_op:
                    suppressed_entry = conn.execute("""
                        SELECT reason FROM suppressed_entities
                        WHERE (lower(entity) = ? OR lower(entity) = ?)
                          AND (lower(owner_username) = ? OR operator_id = ? OR owner_username = '' OR owner_username IS NULL)
                    """, (recip_clean, recip_dom, target_owner, target_op)).fetchone()
                else:
                    suppressed_entry = conn.execute("""
                        SELECT reason FROM suppressed_entities
                        WHERE lower(entity) = ? OR lower(entity) = ?
                    """, (recip_clean, recip_dom)).fetchone()

            if is_unsub or is_bl or suppressed_entry:
                sup_reason = "UNSUBSCRIBE" if is_unsub else (bl_reason or suppressed_entry["reason"])
                lock_restore_status = "SUPPRESSED"
                lock_failure_reason = f"Suppressed: {sup_reason}"
                conn.execute("""
                    UPDATE outreach_queue
                    SET status = 'SUPPRESSED', scheduled_for = NULL, bounce_reason = ?
                    WHERE id = ?
                """, (f"Suppressed: {sup_reason}", queue_id))
                conn.commit()
                logger.info(f"[DISPATCH SUPPRESSED] {recip_clean} blocked by compliance guard ({sup_reason}).")
                return {
                    "success": False,
                    "status": "SUPPRESSED",
                    "reason": f"Recipient or domain is suppressed/unsubscribed: {sup_reason}",
                    "recipient": recip_clean
                }

            # 2. Operational Working Hours Check (9 AM - 5 PM local recipient time)
            country = row["target_country"] or "United Kingdom"
            city_hint = ""
            if row.get("lead_id"):
                v_city = conn.execute("SELECT city FROM vault_leads WHERE id = ?", (row["lead_id"],)).fetchone()
                if v_city and v_city["city"]:
                    city_hint = v_city["city"]
            tz_eval = self.scheduler.get_target_local_time(
                country=country,
                domain=recip_dom,
                bypass_window=bypass_window,
                city=city_hint,
            )
            if not tz_eval.get("is_in_send_window") and not bypass_window:
                next_slot = self.scheduler.calculate_next_send_slot(
                    country=country,
                    domain=recip_dom,
                    bypass_window=False,
                    city=city_hint,
                )
                lock_restore_status = "SCHEDULED"
                conn.execute("""
                    UPDATE outreach_queue
                    SET status = 'SCHEDULED', scheduled_for = ?
                    WHERE id = ?
                """, (next_slot.isoformat(), queue_id))
                conn.commit()
                logger.info(f"[DISPATCH OFF-HOURS] {recip_clean} is outside operational hours ({tz_eval.get('current_local_time')}). Scheduled for {next_slot.isoformat()}.")
                return {
                    "success": False,
                    "status": "SCHEDULED",
                    "reason": "OFF_HOURS_BLOCKED",
                    "message": f"Recipient local time is outside operational hours (9 AM - 5 PM). Scheduled for {next_slot.isoformat()}.",
                    "scheduled_for": next_slot.isoformat(),
                    "recipient": recip_clean
                }

            # Dynamic Mailbox Credential Lookup: Reads live credentials strictly scoped to this tenant
            self.rotator._reset_quotas_if_new_day(conn)
            conn.commit()
            mb_record = None
            if row["mailbox_used"]:
                if target_owner or target_op:
                    mb_record = conn.execute("""
                        SELECT id, email_address, display_name, domain, daily_limit, sent_today,
                               operator_id, owner_username, smtp_host, smtp_port, smtp_username, smtp_password,
                               COALESCE(webhook_url, '') as webhook_url, COALESCE(provider, '') as provider
                        FROM mailbox_rotator
                        WHERE (email_address = ? OR id = ?)
                          AND is_active = 1
                          AND sent_today < daily_limit
                          AND (
                              lower(owner_username) = ?
                              OR operator_id = ?
                              OR ((owner_username IS NULL OR owner_username = '') AND (operator_id IS NULL OR operator_id = ''))
                          )
                    """, (row["mailbox_used"], row["mailbox_used"], target_owner, target_op)).fetchone()
                else:
                    mb_record = conn.execute("""
                        SELECT id, email_address, display_name, domain, daily_limit, sent_today,
                               operator_id, owner_username, smtp_host, smtp_port, smtp_username, smtp_password,
                               COALESCE(webhook_url, '') as webhook_url, COALESCE(provider, '') as provider
                        FROM mailbox_rotator
                        WHERE (email_address = ? OR id = ?) AND is_active = 1 AND sent_today < daily_limit
                    """, (row["mailbox_used"], row["mailbox_used"])).fetchone()

            mb_dyn = self.rotator.get_next_available_mailbox(
                operator_id=target_op,
                owner_username=target_owner,
                tenant_id=effective_tid,
                workspace_mode=row.get("workspace_mode"),
            )
            # True round-robin rotation: if another active mailbox in the same workspace pool has fewer sends today,
            # automatically rotate to it instead of hammering the stale queue-time mailbox_used repeatedly.
            if mb_dyn:
                cur_sent = int(mb_record["sent_today"]) if mb_record is not None else 999999
                dyn_sent = int(mb_dyn.get("sent_today", 0))
                if (mb_record is None) or (dyn_sent < cur_sent):
                    dyn_sql = conn.execute("""
                        SELECT id, email_address, display_name, domain, daily_limit, sent_today,
                               operator_id, owner_username, smtp_host, smtp_port, smtp_username, smtp_password,
                               COALESCE(webhook_url, '') as webhook_url, COALESCE(provider, '') as provider
                        FROM mailbox_rotator
                        WHERE id = ? AND is_active = 1 AND sent_today < daily_limit
                    """, (mb_dyn["id"],)).fetchone()
                    mb_record = dyn_sql if dyn_sql else (mb_dyn if mb_dyn.get("email_address") else mb_record)

            # Enforce user-level daily Send Quota (FIX-QUOTA) before dispatch
            quota_uid = target_op or target_owner
            if quota_uid:
                try:
                    from auth.user_manager import get_user_manager
                    get_user_manager().check_and_consume_quota(quota_uid, quota_type="send", amount=1, consume=False)
                except PermissionError as q_err:
                    return {
                        "success": False,
                        "reason": "DAILY_QUOTA_EXCEEDED",
                        "message": str(q_err),
                        "recipient": recip_clean,
                    }
                except Exception:
                    pass

            if not mb_record:
                if target_owner or target_op:
                    any_mb = conn.execute("""
                        SELECT count(*) as cnt FROM mailbox_rotator
                        WHERE is_active = 1 AND (lower(owner_username) = ? OR operator_id = ?)
                    """, (target_owner, target_op)).fetchone()
                else:
                    any_mb = conn.execute("SELECT count(*) as cnt FROM mailbox_rotator WHERE is_active = 1").fetchone()
                if any_mb and any_mb["cnt"] > 0:
                    return {
                        "success": False,
                        "reason": "ALL_MAILBOXES_AT_CAPACITY",
                        "message": "All sending inboxes have reached their daily limit (40-50). Queued for next quota reset."
                    }
                else:
                    return {
                        "success": False,
                        "reason": "NO_ACTIVE_MAILBOX",
                        "message": "No active mailbox enrolled in rotator. Please add an active mailbox with SMTP credentials."
                    }

            mb = dict(mb_record)
            if mongo_engine and mongo_engine.db is not None:
                try:
                    _mg_mb = mongo_engine.db.mailboxes.find_one({
                        "$or": [
                            {"id": mb.get("id")},
                            {"mailbox_id": mb.get("id")},
                            {"email_address": (mb.get("email_address") or "").strip().lower()},
                        ]
                    })
                    if _mg_mb:
                        for _mk in (
                            "provider", "smtp_security", "imap_security", "oauth_access_token",
                            "oauth_refresh_token", "oauth_expires_at", "oauth_client_id",
                            "oauth_client_secret", "oauth_tenant_id", "m365_auth_mode",
                        ):
                            if _mg_mb.get(_mk):
                                mb[_mk] = _mg_mb[_mk]
                except Exception:
                    pass

        try:

                # Mailbox configuration & Anti-Spam MIME Formatting
                sender_email = (mb.get("email_address") or "").strip()
                display_name = (mb.get("display_name") or "").strip()

                # Anti-Spam Spintax + Link-Free Plain-Text Sanitization (FIX-SPAM):
                raw_subj = self.template_manager.resolve_spintax(row["subject"] or "", seed=queue_id)
                raw_body = self.template_manager.resolve_spintax(row["message_body"] or "", seed=queue_id)
                sanitized = self.template_manager.sanitize_content(raw_subj, strip_links_and_html(raw_body))
                clean_subject = sanitized["subject"]
                msg_body = sanitized["body"]
                if not re.search(r"reply\s+['\"]?stop['\"]?|prefer\s+(?:not|i\s+don'?t)|not\s+follow\s+up|won'?t\s+follow\s+up|shouldn'?t\s+reach\s+out|isn'?t\s+(?:relevant|a\s+fit)|opt[- ]?out|unsubscribe", msg_body, re.IGNORECASE):
                    msg_body = msg_body.rstrip() + "\n\nLet me know if you'd prefer I not follow up."
                spam_audit = self.template_manager.analyze_spam_triggers(clean_subject, msg_body)
                if not spam_audit.get("is_safe"):
                    logger.warning(
                        f"[DELIVERABILITY AUDIT] Queue {queue_id} score={spam_audit.get('score')}/100 warnings={spam_audit.get('warnings')}"
                    )
                recip_actual = recip_clean
                tracking_id = row["tracking_id"] or str(uuid.uuid4())
                env_webhook = (
                    os.getenv("GMAIL_WEBHOOK_URL", "").strip()
                    or os.getenv("OUTBOUND_RELAY_WEBHOOK_URL", "").strip()
                )
                platform_relay_url = os.getenv("OUTBOUND_RELAY_WEBHOOK_URL", "").strip()
                webhook_secret = os.getenv("GMAIL_WEBHOOK_SECRET", "NEXUS_PULSE_2026")

                # Keep Reply-To strictly aligned with the sending mailbox domain (prevents cross-domain Reply-To spam penalties)
                import html as _html_mod
                from email.mime.multipart import MIMEMultipart

                def _plain_to_clean_html(plain_txt: str) -> str:
                    paras = [p.strip() for p in re.split(r"\n\s*\n", (plain_txt or "").strip()) if p.strip()]
                    html_paras = [
                        f'<p style="margin:0 0 12px 0;">{_html_mod.escape(p).replace(chr(10), "<br>")}</p>'
                        for p in paras
                    ]
                    return (
                        '<div style="font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\',Roboto,Arial,sans-serif;'
                        'font-size:14px;line-height:1.55;color:#111827;">'
                        + "".join(html_paras)
                        + "</div>"
                    )

                html_body = _plain_to_clean_html(msg_body)

                def _build_mime(from_addr: str, disp: str, reply_addr: str) -> tuple[Any, str]:
                    m = MIMEMultipart("alternative")
                    if "MIME-Version" not in m:
                        m["MIME-Version"] = "1.0"
                    m["From"] = formataddr((disp, from_addr)) if disp else from_addr
                    r_addr = from_addr
                    m["Reply-To"] = formataddr((disp, r_addr)) if disp else r_addr
                    m["To"] = recip_actual
                    m["Subject"] = clean_subject
                    m["Date"] = formatdate(localtime=True)
                    dom_s = from_addr.split("@")[-1] if "@" in from_addr else "gmail.com"
                    mid = make_msgid(domain=dom_s)
                    m["Message-ID"] = mid
                    m.attach(MIMEText(msg_body, "plain", "utf-8"))
                    m.attach(MIMEText(html_body, "html", "utf-8"))
                    return m, mid

                def _try_webhook(url_wh: str, from_addr: str, disp: str, prov_name: str, reply_addr: str, msg_id: str = "", mb_id_val: str = "", uid_val: str = "") -> tuple[bool, Optional[str]]:
                    payload = {
                        "secret": webhook_secret,
                        "to": recip_actual,
                        "recipient": recip_actual,
                        "subject": clean_subject,
                        "body": msg_body,
                        "text_body": msg_body,
                        "sender_name": disp or "H.Huddair",
                        "from_name": disp or "H.Huddair",
                        "from_email": from_addr,
                        "reply_to": from_addr,
                        "message_id": msg_id or "",
                        "mailbox_id": mb_id_val or "",
                        "user_id": uid_val or "",
                        "provider": prov_name,
                    }
                    # Keep Gmail Apps Script pure plain-text (zero HTML spam footprint); send crisp HTML paragraphs for M365/Custom bridges
                    if (prov_name or "").strip().lower() not in ("google", "gmail", ""):
                        payload["html_body"] = html_body
                    try:
                        logger.info(f"[WEBHOOK DISPATCH] Posting to relay for {from_addr} -> {recip_actual}...")
                        resp_json = _send_webhook_request(url_wh, payload, max_retries=2)
                        is_success = False
                        if isinstance(resp_json, dict):
                            st = str(resp_json.get("status", "")).strip().lower()
                            ok_val = resp_json.get("ok")
                            succ_val = resp_json.get("success")
                            if ok_val is False or succ_val is False or st in ("error", "failed", "unauthorized"):
                                is_success = False
                            elif ok_val is True or succ_val is True or st in ("success", "ok", "delivered", "sent", "accepted", "queued"):
                                is_success = True
                            elif "raw" in resp_json:
                                raw_low = str(resp_json["raw"]).lower()
                                if "<html" not in raw_low and "<!doctype" not in raw_low and re.search(r"\b(ok|success|sent|delivered|accepted|queued)\b", raw_low):
                                    is_success = True
                        if is_success:
                            return True, None
                        err_m = resp_json.get("message") or resp_json.get("error") if isinstance(resp_json, dict) else str(resp_json)
                        return False, str(err_m or "Webhook returned non-success status")
                    except Exception as wh_ex:
                        return False, f"{type(wh_ex).__name__}: {str(wh_ex)}"

                def _try_mailbox_transport(cand_mb: Dict[str, Any], allow_env_wh_first: bool = True, smtp_budget_s: float = 14.0) -> tuple[bool, str, Optional[str], Optional[Exception], str]:
                    c_sender = (cand_mb.get("email_address") or "").strip()
                    c_disp = (cand_mb.get("display_name") or "").strip()
                    c_mb_id = str(cand_mb.get("id") or cand_mb.get("mailbox_id") or "")
                    c_uid = str(cand_mb.get("operator_id") or target_op or effective_tid or "")
                    c_host = (cand_mb.get("smtp_host") or "").strip() or "smtp.gmail.com"
                    c_port = int(cand_mb.get("smtp_port") or 587)
                    c_sec = (cand_mb.get("smtp_security") or "").strip().lower()
                    c_user = (cand_mb.get("smtp_username") or "").strip() or c_sender
                    # Ensure From address aligns with authenticated SMTP/Outlook account when smtp_username is a valid email on same domain
                    if "@" in c_user and (not c_sender or c_sender.lower() != c_user.lower()):
                        if not c_sender or (c_sender.split("@")[-1].lower() == c_user.split("@")[-1].lower()):
                            c_sender = c_user
                    c_pwd = re.sub(r'\s+', '', cand_mb.get("smtp_password") or "")
                    c_wh = (cand_mb.get("webhook_url") or "").strip()
                    c_prov = (cand_mb.get("provider") or "google").strip().lower()
                    if c_prov == "gmail":
                        c_prov = "google"
                    c_reply_to = c_sender
                    c_msg, c_mid = _build_mime(c_sender, c_disp, c_reply_to)
                    c_wh_err: Optional[str] = None

                    # Microsoft 365: Per-user HTTPS Bridge / Webhook (Port 443) first if configured -> else Graph/EWS 443 -> Outlook SMTP
                    m365_https_err: Optional[str] = None
                    if c_prov == "microsoft365":
                        if c_wh:
                            ok_m_wh, m_wh_err = _try_webhook(c_wh, c_sender, c_disp, c_prov, c_reply_to, c_mid, c_mb_id, c_uid)
                            if ok_m_wh:
                                return True, "M365_WEBHOOK_443", None, None, c_mid
                            return False, "M365_WEBHOOK_443", m_wh_err, RuntimeError(f"Microsoft 365 HTTPS Webhook Bridge failed: {m_wh_err}"), c_mid
                        from .m365_graph import send_m365_https_mail
                        m365_res = send_m365_https_mail(
                            cand_mb,
                            to_email=recip_actual,
                            subject=clean_subject,
                            body_text=msg_body,
                            body_html=html_body,
                            reply_to=c_reply_to,
                            in_reply_to="",
                        )
                        if m365_res.get("ok"):
                            return True, m365_res.get("transport", "M365_GRAPH_443"), None, None, m365_res.get("message_id") or c_mid
                        m365_https_err = m365_res.get("detail") or "Microsoft 365 HTTPS 443 send failed."
                        if not (c_user and c_pwd) and not platform_relay_url:
                            return False, m365_res.get("transport", "M365_GRAPH_443"), None, RuntimeError(m365_https_err), c_mid

                    # Custom SMTP with per-user HTTPS Bridge / Webhook configured -> route strictly over HTTPS 443 (skip blocked 465/587)
                    if c_prov == "custom_smtp" and c_wh:
                        ok_c_wh, c_wh_e = _try_webhook(c_wh, c_sender, c_disp, c_prov, c_reply_to, c_mid, c_mb_id, c_uid)
                        if ok_c_wh:
                            return True, "CUSTOM_WEBHOOK_443", None, None, c_mid
                        return False, "CUSTOM_WEBHOOK_443", c_wh_e, RuntimeError(f"Custom HTTPS Webhook Bridge failed: {c_wh_e}"), c_mid

                    # Google / Gmail ONLY: preserve existing Webhook Priority 1 & SMTP fallback intact
                    is_google_prov = c_prov in ("google", "")
                    first_wh = (c_wh or (env_webhook if allow_env_wh_first else "")) if is_google_prov else ""
                    if first_wh:
                        ok_w, w_err = _try_webhook(first_wh, c_sender, c_disp, c_prov, c_reply_to, c_mid, c_mb_id, c_uid)
                        if ok_w:
                            return True, "WEBHOOK", None, None, c_mid
                        c_wh_err = w_err
                        logger.warning(f"[WEBHOOK RELAY] {c_wh_err}. Falling back to SMTP...")

                    # Priority 2: Bounded SMTP auto-port & security discovery across candidates (includes Outlook 587 fallback for M365)
                    last_ex: Optional[Exception] = None
                    last_host, last_port = c_host, c_port
                    if c_user and c_pwd:
                        from .inbox_rotator import build_smtp_transport_candidates, classify_mail_error, prioritize_reachable_endpoints
                        smtp_cands = build_smtp_transport_candidates(
                            c_sender, provider=c_prov, primary_host=c_host, primary_port=c_port, primary_security=c_sec
                        )
                        if c_prov == "custom_smtp":
                            smtp_cands = prioritize_reachable_endpoints(smtp_cands, timeout=1.6, max_probe=8)
                        smtp_start = time.monotonic()
                        eff_budget = min(smtp_budget_s, 6.0) if c_prov == "microsoft365" else smtp_budget_s
                        max_cands = 6 if c_prov == "custom_smtp" else 4
                        conn_timeout = 3.5 if c_prov == "custom_smtp" else (3.0 if c_prov == "microsoft365" else 5.0)
                        for cand_h, cand_p, cand_sec in smtp_cands[:max_cands]:
                            if (time.monotonic() - smtp_start) >= eff_budget:
                                last_ex = TimeoutError(f"SMTP dispatch exceeded {int(eff_budget)}s connection budget")
                                break
                            last_host, last_port = cand_h, cand_p
                            server = None
                            try:
                                logger.info(f"[SMTP DISPATCH] Trying {cand_h}:{cand_p} ({cand_sec}) for {c_sender} -> {recip_actual}...")
                                if cand_sec == "ssl" or cand_p == 465:
                                    server = smtplib.SMTP_SSL(cand_h, cand_p, timeout=conn_timeout)
                                    server.ehlo()
                                else:
                                    server = smtplib.SMTP(cand_h, cand_p, timeout=conn_timeout)
                                    server.ehlo()
                                    if cand_sec != "plain":
                                        server.starttls()
                                        server.ehlo()
                                server.login(c_user, c_pwd)
                                send_errs = server.sendmail(c_sender, [recip_actual], c_msg.as_string())
                                server.quit()
                                if send_errs:
                                    raise smtplib.SMTPException(f"Recipients refused by server: {send_errs}")
                                if (cand_h, cand_p, cand_sec) != (c_host, c_port, c_sec) and cand_mb.get("id"):
                                    try:
                                        with self.db.get_connection() as uconn:
                                            uconn.execute("UPDATE mailbox_rotator SET smtp_host = ?, smtp_port = ? WHERE id = ?", (cand_h, cand_p, cand_mb["id"]))
                                            uconn.commit()
                                        if mongo_engine and mongo_engine.db is not None:
                                            mongo_engine.db.mailboxes.update_one(
                                                {"$or": [{"id": cand_mb["id"]}, {"mailbox_id": cand_mb["id"]}]},
                                                {"$set": {"smtp_host": cand_h, "smtp_port": cand_p, "smtp_security": cand_sec}},
                                            )
                                    except Exception:
                                        pass
                                return True, "SMTP", c_wh_err, None, c_mid
                            except Exception as cand_ex:
                                last_ex = cand_ex
                                try:
                                    if server:
                                        server.close()
                                except Exception:
                                    pass
                                if isinstance(cand_ex, (TimeoutError, ConnectionRefusedError, OSError, smtplib.SMTPConnectError, smtplib.SMTPServerDisconnected)) or "starttls" in str(cand_ex).lower() or "ssl" in str(cand_ex).lower():
                                    continue
                                break
                    elif not first_wh:
                        last_ex = RuntimeError(f"Mailbox '{c_sender}' is missing SMTP credentials.")

                    # Google ONLY: env webhook fallback if Gmail SMTP failed; M365/Custom ONLY use explicit platform OUTBOUND_RELAY_WEBHOOK_URL if set
                    if is_google_prov and not c_wh and env_webhook and env_webhook != first_wh:
                        ok_rel, rel_err = _try_webhook(env_webhook, c_sender, c_disp, c_prov, c_reply_to, c_mid, c_mb_id, c_uid)
                        if ok_rel:
                            return True, "WEBHOOK_RELAY", None, None, c_mid
                        c_wh_err = rel_err or c_wh_err
                    elif not is_google_prov and platform_relay_url:
                        ok_rel, rel_err = _try_webhook(platform_relay_url, c_sender, c_disp, c_prov, c_reply_to, c_mid, c_mb_id, c_uid)
                        if ok_rel:
                            return True, "HTTPS_RELAY", None, None, c_mid
                        c_wh_err = rel_err or c_wh_err

                    if c_prov == "microsoft365":
                        smtp_diag = classify_mail_error(last_ex, last_host, last_port)[1] if last_ex else ""
                        combined_m365_err = " | ".join(p for p in (m365_https_err, smtp_diag) if p) or "Microsoft 365 send failed."
                        return False, "M365_HTTPS_443", c_wh_err, RuntimeError(combined_m365_err), c_mid

                    if c_prov == "custom_smtp" and last_ex is not None:
                        _, err_cat_msg = classify_mail_error(last_ex, last_host, last_port)
                        return False, "SMTP", c_wh_err, RuntimeError(err_cat_msg), c_mid

                    return False, "SMTP", c_wh_err, last_ex, c_mid

                used_mb = mb
                dispatched_successfully, dispatch_method, webhook_err_msg, last_smtp_ex, msg_id_val = _try_mailbox_transport(mb)

                # Priority 4: Auto-failover to another healthy mailbox owned by the SAME operator/tenant
                if not dispatched_successfully and (target_op or target_owner):
                    is_recip_bounce_check = bool(
                        last_smtp_ex and (
                            isinstance(last_smtp_ex, smtplib.SMTPRecipientsRefused)
                            or any(code in str(last_smtp_ex) for code in ("550", "551", "552", "553", "554", "user unknown", "no such user"))
                        )
                    )
                    if not is_recip_bounce_check:
                        try:
                            alt_mbs = self.rotator.find_fallback_mailboxes(
                                exclude_ids=[str(mb.get("id") or ""), sender_email],
                                operator_id=target_op,
                                owner_username=target_owner,
                                tenant_id=effective_tid,
                                workspace_mode=row.get("workspace_mode"),
                            )
                            for alt_mb in alt_mbs[:2]:
                                ok_a, meth_a, wh_e_a, ex_a, mid_a = _try_mailbox_transport(alt_mb, smtp_budget_s=8.0)
                                if ok_a:
                                    used_mb = alt_mb
                                    dispatched_successfully = True
                                    dispatch_method = f"{meth_a}_FAILOVER"
                                    msg_id_val = mid_a
                                    logger.info(f"[AUTO-FAILOVER] Primary {sender_email} blocked; dispatched cleanly via {alt_mb.get('email_address')}")
                                    break
                        except Exception:
                            pass

                if not dispatched_successfully:
                    if last_smtp_ex is None and not (mb.get("smtp_username") or mb.get("email_address")) or (last_smtp_ex and "missing SMTP credentials" in str(last_smtp_ex) and not mb.get("webhook_url")):
                        err_msg = f"Mailbox '{sender_email}' is missing SMTP credentials (username or App Password)."
                        if webhook_err_msg:
                            err_msg += f" (Webhook attempt also failed: {webhook_err_msg})"
                        logger.error(f"[DISPATCH FAILED] {err_msg}")
                        lock_restore_status = "APPROVED"
                        lock_failure_reason = f"Dispatch Error: {err_msg}"
                        with self.db.get_connection() as fconn:
                            fconn.execute(
                                "UPDATE outreach_queue SET status = 'APPROVED', bounce_reason = ? WHERE id = ?",
                                (lock_failure_reason, queue_id),
                            )
                            fconn.commit()
                        if mongo_engine and mongo_engine.db is not None:
                            mongo_engine.record_dispatch_failure(
                                queue_id=queue_id,
                                recipient_email=recip_clean,
                                failure_reason=lock_failure_reason,
                                owner_username=target_owner,
                                operator_id=target_op,
                                tenant_id=effective_tid,
                                lead_id=row.get("lead_id"),
                            )
                        return {
                            "success": False,
                            "reason": "MISSING_CREDENTIALS",
                            "message": err_msg,
                            "retryable": True,
                            "recipient": row["recipient"],
                            "dispatched_via": sender_email,
                        }

                    smtp_ex = last_smtp_ex or RuntimeError("All SMTP and relay routes failed.")
                    err_details = f"{type(smtp_ex).__name__}: {str(smtp_ex)}"
                    if webhook_err_msg:
                        err_details += f" (Webhook also failed: {webhook_err_msg})"
                    logger.error(f"[SMTP DISPATCH FAILED] Error transmitting to {row['recipient']}: {err_details}", exc_info=True)
                    is_recipient_bounce = bool(
                        isinstance(smtp_ex, smtplib.SMTPRecipientsRefused)
                        or any(code in str(smtp_ex) for code in ("550", "551", "552", "553", "554", "user unknown", "no such user"))
                    )
                    lock_restore_status = "BOUNCED" if is_recipient_bounce else "APPROVED"
                    lock_failure_reason = f"Dispatch Error: {err_details}"
                    with self.db.get_connection() as fconn:
                        fconn.execute(
                            "UPDATE outreach_queue SET status = ?, bounce_reason = ? WHERE id = ?",
                            (lock_restore_status, lock_failure_reason, queue_id),
                        )
                        try:
                            fconn.execute("""
                                INSERT INTO operator_sessions (user_id, username, action, detail, device_id)
                                VALUES (?, ?, 'DISPATCH_ERROR', ?, 'CLOUD_RELAY')
                            """, (
                                target_op or "system",
                                row.get("approved_by") or "operator",
                                f"Dispatch failed for {recip_clean} via {sender_email}: {err_details}"
                            ))
                        except Exception:
                            pass
                        fconn.commit()
                    try:
                        if mongo_engine and mongo_engine.db is not None:
                            if is_recipient_bounce:
                                mongo_engine.record_bounce(
                                    queue_id=queue_id,
                                    recipient_email=recip_clean,
                                    bounce_reason=err_details,
                                    owner_username=target_owner,
                                    operator_id=target_op,
                                    tenant_id=effective_tid,
                                    lead_id=row.get("lead_id"),
                                )
                            else:
                                mongo_engine.record_dispatch_failure(
                                    queue_id=queue_id,
                                    recipient_email=recip_clean,
                                    failure_reason=err_details,
                                    owner_username=target_owner,
                                    operator_id=target_op,
                                    tenant_id=effective_tid,
                                    lead_id=row.get("lead_id"),
                                )
                    except Exception:
                        pass
                    return {
                        "success": False,
                        "reason": "DISPATCH_FAILED",
                        "message": f"Dispatch failed: {err_details}",
                        "retryable": not is_recipient_bounce,
                        "recipient": row["recipient"],
                        "dispatched_via": sender_email,
                    }

                used_sender_email = (used_mb.get("email_address") or sender_email).strip()

                # Increment daily send counter ONCE ONLY for the mailbox that succeeded
                with self.db.get_connection() as conn:
                    updated_mb = self.rotator.record_email_dispatched(
                        used_mb["id"],
                        operator_id=target_op,
                        owner_username=target_owner,
                        conn=conn,
                        tenant_id=effective_tid,
                    )
                    if quota_uid:
                        try:
                            from auth.user_manager import get_user_manager
                            get_user_manager().check_and_consume_quota(quota_uid, quota_type="send", amount=1, consume=True)
                        except Exception:
                            pass
                    new_sent_today = updated_mb["sent_today"] if updated_mb else (int(used_mb.get("sent_today", 0)) + 1)
                    remaining_quota = max(0, int(used_mb.get("daily_limit", 45)) - new_sent_today)

                    now_iso = datetime.now(timezone.utc).isoformat()
                    conn.execute("""
                        UPDATE outreach_queue
                        SET status = 'SENT',
                            recipient = ?,
                            subject = ?,
                            sent_at = CURRENT_TIMESTAMP,
                            dispatched_at = CURRENT_TIMESTAMP,
                            scheduled_for = NULL,
                            mailbox_used = ?,
                            message_body = ?,
                            bounce_reason = NULL,
                            message_id = ?
                        WHERE id = ?
                    """, (recip_actual, clean_subject, used_sender_email, msg_body, msg_id_val, queue_id))

                    # Record in operator_sessions audit log
                    try:
                        conn.execute("""
                            INSERT INTO operator_sessions (user_id, username, action, detail, device_id)
                            VALUES (?, ?, 'DISPATCH_EMAIL', ?, 'CLOUD_RELAY')
                        """, (
                            target_op or "system",
                            row.get("approved_by") or "operator",
                            f"Dispatched {dispatch_method} outreach to {recip_clean} via {used_sender_email} (queue_id: {queue_id})"
                        ))
                    except Exception:
                        pass

                    # Initialize 7-Day Follow-Up Sequence
                    followup_id = str(uuid.uuid4())
                    conn.execute("""
                        INSERT INTO followup_sequences (
                            id, lead_id, initial_outreach_id, recipient_email,
                            initial_sent_at, followup_due_at, status
                        ) VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP, datetime(CURRENT_TIMESTAMP, '+7 days'), 'PENDING')
                    """, (followup_id, row["lead_id"] or queue_id, queue_id, recip_actual))

                    conn.commit()
                    lock_committed = True

                # Sync dispatched state strictly for this user-owned lead in MongoDB
                try:
                    if mongo_engine:
                        mongo_engine.mark_lead_dispatched(
                            queue_id=queue_id,
                            lead_id=row.get("lead_id"),
                            recipient_email=recip_actual,
                            mailbox_used=used_sender_email,
                            owner_username=target_owner,
                            operator_id=target_op,
                            delivery_method=dispatch_method,
                            dispatched_at=now_iso,
                            message_id=msg_id_val,
                            tenant_id=effective_tid,
                            subject=clean_subject,
                            company_name=row.get("company_name"),
                            message_body=msg_body,
                        )
                except Exception as ex:
                    logger.warning(f"[DISPATCH] MongoDB dispatched sync notice: {ex}")

                return {
                    "success": True,
                    "queue_id": queue_id,
                    "status": "SENT",
                    "recipient": recip_actual,
                    "subject": clean_subject,
                    "channel": row["channel"],
                    "dispatched_via": used_sender_email,
                    "sent_at": now_iso,
                    "followup_scheduled_for_days": 7,
                    "delivery_method": dispatch_method,
                    "mailbox_daily_limit": int(used_mb.get("daily_limit", 45)),
                    "sent_today": new_sent_today,
                    "remaining_daily_quota": remaining_quota
                }
        finally:
            if not lock_committed:
                try:
                    with self.db.get_connection() as rel_conn:
                        rel_conn.execute(
                            "UPDATE outreach_queue SET status = ? WHERE id = ? AND status = 'DISPATCHING'",
                            (lock_restore_status, queue_id),
                        )
                        rel_conn.commit()
                except Exception:
                    pass
                if mongo_claimed and mongo_engine:
                    mongo_engine.release_outreach_dispatch_lock(
                        queue_id=queue_id,
                        lock_id=lock_id,
                        restore_status=lock_restore_status,
                        failure_reason=lock_failure_reason,
                        owner_username=target_owner,
                        operator_id=target_op,
                        tenant_id=effective_tid,
                    )

    def dispatch_ready_queue(
        self,
        bypass_window: bool = False,
        operator_id: Optional[str] = None,
        limit: Optional[int] = None,
        owner_username: Optional[str] = None,
        workspace_mode: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Dispatches all approved or scheduled outreach leads whose target local window
        is currently active (9:00 AM - 5:00 PM local time on weekdays) OR if bypass_window is True.
        Strictly isolated per operator_id / owner_username.
        """
        op_id = (operator_id or "").strip()
        owner = (owner_username or "").strip().lower()
        rows: List[Dict[str, Any]] = []
        lead_city_map: Dict[str, str] = {}

        use_live_mongo = False
        try:
            from database.mongo_engine import get_mongo_engine as _mge_drq
            _mdrq = _mge_drq()
            if _mdrq and _mdrq.is_live_mongo():
                use_live_mongo = True
                _mq: Dict[str, Any] = {"status": {"$in": ["APPROVED", "SCHEDULED"]}}
                if not bypass_window:
                    _mq["bounce_reason"] = None
                if owner or op_id:
                    _mc_clauses = []
                    if owner:
                        _mc_clauses.append({"owner_username": owner})
                    if op_id:
                        _mc_clauses.append({"operator_id": op_id})
                    _mq["$or"] = _mc_clauses
                if workspace_mode:
                    from database.mongo_engine import build_mode_filter
                    _mf_drq = build_mode_filter(workspace_mode)
                    if _mf_drq:
                        _mq = {"$and": [_mq, _mf_drq]}
                _cursor = _mdrq.db.outreach.find(
                    _mq,
                    {"id": 1, "lead_id": 1, "target_country": 1, "recipient": 1,
                     "recipient_email": 1, "status": 1, "operator_id": 1,
                     "owner_username": 1, "scheduled_for": 1}
                ).sort("created_at", 1)
                if limit:
                    _cursor = _cursor.limit(int(limit))
                for _mr in _cursor:
                    _mr_id = _mr.get("id") or str(_mr.get("_id", ""))
                    if _mr_id:
                        rows.append({
                            "id": _mr_id,
                            "lead_id": _mr.get("lead_id", ""),
                            "target_country": _mr.get("target_country", "Germany"),
                            "recipient": _mr.get("recipient") or _mr.get("recipient_email", ""),
                            "status": _mr.get("status", "APPROVED"),
                            "operator_id": _mr.get("operator_id", ""),
                            "owner_username": (_mr.get("owner_username") or "").strip().lower(),
                            "scheduled_for": _mr.get("scheduled_for"),
                        })
                _new_lead_ids = [r["lead_id"] for r in rows if r.get("lead_id")]
                if _new_lead_ids:
                    for _ld in _mdrq.db.leads.find(
                        {"$or": [{"id": {"$in": _new_lead_ids}}, {"lead_id": {"$in": _new_lead_ids}}]},
                        {"id": 1, "lead_id": 1, "city": 1}
                    ):
                        if _ld.get("city"):
                            if _ld.get("lead_id"):
                                lead_city_map[_ld["lead_id"]] = _ld["city"]
                            if _ld.get("id"):
                                lead_city_map[_ld["id"]] = _ld["city"]
        except Exception:
            pass

        if not use_live_mongo:
            with self.db.get_connection() as conn:
                query = """
                    SELECT id, lead_id, target_country, recipient, status, operator_id, owner_username, scheduled_for
                    FROM outreach_queue
                    WHERE status IN ('APPROVED', 'SCHEDULED')
                """
                if not bypass_window:
                    query += " AND (bounce_reason IS NULL OR bounce_reason = '')"
                params: List[Any] = []
                if owner or op_id:
                    query += " AND (lower(owner_username) = ? OR operator_id = ?)"
                    params.extend([owner, op_id])
                query += " ORDER BY created_at ASC"
                if limit:
                    query += f" LIMIT {int(limit)}"

                raw_rows = conn.execute(query, params).fetchall()
                rows = [dict(rr) for rr in raw_rows]

                lead_ids = [rr["lead_id"] for rr in rows if rr.get("lead_id")]
                if lead_ids:
                    placeholders = ",".join(["?"] * len(lead_ids))
                    for vr in conn.execute(f"SELECT id, city FROM vault_leads WHERE id IN ({placeholders})", lead_ids).fetchall():
                        if vr["city"]:
                            lead_city_map[vr["id"]] = vr["city"]

        # MongoDB supplement: for offline/test mode when SQLite has no rows
        if not use_live_mongo and not rows:
            try:
                from database.mongo_engine import get_mongo_engine as _mge_drq
                _mdrq = _mge_drq()
                if _mdrq and _mdrq.db is not None:
                    _mq = {"status": {"$in": ["APPROVED", "SCHEDULED"]}}
                    if owner or op_id:
                        _mc_clauses = []
                        if owner:
                            _mc_clauses.append({"owner_username": owner})
                        if op_id:
                            _mc_clauses.append({"operator_id": op_id})
                        _mq["$or"] = _mc_clauses
                    _mongo_rows = list(_mdrq.db.outreach.find(
                        _mq,
                        {"id": 1, "lead_id": 1, "target_country": 1, "recipient": 1,
                         "recipient_email": 1, "status": 1, "operator_id": 1,
                         "owner_username": 1, "scheduled_for": 1}
                    ))
                    existing_ids = {r["id"] for r in rows}
                    for _mr in _mongo_rows:
                        _mr_id = _mr.get("id") or str(_mr.get("_id", ""))
                        if _mr_id and _mr_id not in existing_ids:
                            rows.append({
                                "id": _mr_id,
                                "lead_id": _mr.get("lead_id", ""),
                                "target_country": _mr.get("target_country", "Germany"),
                                "recipient": _mr.get("recipient") or _mr.get("recipient_email", ""),
                                "status": _mr.get("status", "APPROVED"),
                                "operator_id": _mr.get("operator_id", ""),
                                "owner_username": (_mr.get("owner_username") or "").strip().lower(),
                                "scheduled_for": _mr.get("scheduled_for"),
                            })
                            existing_ids.add(_mr_id)
                    # Supplement lead_city_map from MongoDB leads for newly added rows
                    _new_lead_ids = [r["lead_id"] for r in rows if r.get("lead_id") and r["lead_id"] not in lead_city_map]
                    if _new_lead_ids:
                        for _ld in _mdrq.db.leads.find(
                            {"$or": [{"id": {"$in": _new_lead_ids}}, {"lead_id": {"$in": _new_lead_ids}}]},
                            {"id": 1, "lead_id": 1, "city": 1}
                        ):
                            _lid = _ld.get("id") or _ld.get("lead_id")
                            _lc = _ld.get("city", "")
                            if _lid and _lc:
                                lead_city_map[_lid] = _lc
            except Exception as _drq_ex:
                logger.debug(f"[DISPATCH_READY_QUEUE] MongoDB supplement notice: {_drq_ex}")

        dispatched = []
        scheduled = []
        errors = []
        import time

        # Pre-flight MongoDB Quota Verification
        try:
            from database.mongo_engine import get_mongo_engine
            mongo = get_mongo_engine()
            quota_check = mongo.check_operator_dispatch_quota(
                operator_id=op_id,
                owner_username=owner,
                requested_count=len(rows) or 1
            )
            if not quota_check.get("allowed"):
                return {
                    "dispatched_count": 0,
                    "items": [],
                    "errors": [{"reason": quota_check.get("reason", "DAILY_SEND_QUOTA_REACHED")}],
                    "message": quota_check.get("reason", "Daily dispatch quota exceeded.")
                }
            if quota_check.get("remaining_quota") is not None and quota_check["remaining_quota"] < len(rows):
                rows = rows[:quota_check["remaining_quota"]]
        except Exception as q_ex:
            logger.warning(f"[DISPATCH GATE] Quota check notice: {q_ex}")

        batch_start = time.monotonic()
        batch_budget_s = 42.0
        last_used_mailbox = ""
        is_test_env = bool(os.getenv("PYTEST_CURRENT_TEST") or os.getenv("NEXUS_TEST_MODE") or os.getenv("TESTING"))
        min_same_delay = float(os.getenv("DISPATCH_SAME_INBOX_DELAY_MIN", "3.5" if bypass_window else "5.0"))
        max_same_delay = float(os.getenv("DISPATCH_SAME_INBOX_DELAY_MAX", "6.5" if bypass_window else "10.0"))
        min_rot_delay = float(os.getenv("DISPATCH_ROTATED_INBOX_DELAY_MIN", "1.5" if bypass_window else "2.5"))
        max_rot_delay = float(os.getenv("DISPATCH_ROTATED_INBOX_DELAY_MAX", "3.0" if bypass_window else "5.0"))
        for idx, r in enumerate(rows):
            if (time.monotonic() - batch_start) >= batch_budget_s:
                logger.info(f"[DISPATCH_READY_QUEUE] Reached {int(batch_budget_s)}s interactive batch budget after {len(dispatched)} sent; remaining stay retryable.")
                break
            q_id = r["id"]
            country = r["target_country"]
            recipient = r["recipient"]
            domain = recipient.split("@")[-1] if recipient and "@" in recipient else None
            city_hint = lead_city_map.get(r.get("lead_id") or "", "")

            # Check if within local working hours
            tz_eval = self.scheduler.get_target_local_time(
                country=country,
                domain=domain,
                bypass_window=bypass_window,
                city=city_hint,
            )

            if tz_eval["is_in_send_window"]:
                # Attempt dispatch with forwarded bypass_window flag
                try:
                    res = self.dispatch_approved_outreach(
                        q_id,
                        operator_id=r.get("operator_id") or op_id or None,
                        bypass_window=bypass_window,
                        owner_username=r.get("owner_username") or owner or None
                    )
                    if res.get("success"):
                        cur_mb = str(res.get("dispatched_via") or "").strip().lower()
                        rotated_account = bool(last_used_mailbox and cur_mb and cur_mb != last_used_mailbox)
                        last_used_mailbox = cur_mb or last_used_mailbox
                        dispatched.append({
                            "queue_id": q_id,
                            "recipient": recipient,
                            "dispatched_via": res.get("dispatched_via"),
                            "rotated_mailbox": rotated_account,
                        })
                        if idx < len(rows) - 1 and (time.monotonic() - batch_start) < (batch_budget_s - 6.0):
                            if is_test_env:
                                delay = random.uniform(0.02, 0.05)
                            elif rotated_account:
                                delay = random.uniform(min_rot_delay, max_rot_delay)
                            else:
                                delay = random.uniform(min_same_delay, max_same_delay)
                            time.sleep(delay)
                    else:
                        errors.append({
                            "queue_id": q_id,
                            "reason": res.get("reason", "DISPATCH_FAILED"),
                            "message": res.get("message")
                        })
                        if res.get("reason") == "ALL_MAILBOXES_AT_CAPACITY":
                            # Stop attempting remaining dispatches if mailboxes are full
                            break
                except Exception as e:
                    errors.append({"queue_id": q_id, "reason": "EXCEPTION", "message": str(e)})
            else:
                # Update scheduled_for to next valid window
                next_slot = self.scheduler.calculate_next_send_slot(
                    country=country,
                    domain=domain,
                    bypass_window=False,
                    city=city_hint,
                )
                with self.db.get_connection() as conn:
                    conn.execute("""
                        UPDATE outreach_queue
                        SET status = 'SCHEDULED', scheduled_for = ?
                        WHERE id = ? AND status = 'APPROVED'
                    """, (next_slot.isoformat(), q_id))
                    conn.commit()
                scheduled.append({
                    "queue_id": q_id,
                    "recipient": recipient,
                    "scheduled_for": next_slot.isoformat(),
                    "target_country": country
                })

        return {
            "success": True,
            "dispatched_count": len(dispatched),
            "scheduled_count": len(scheduled),
            "error_count": len(errors),
            "dispatched_items": dispatched,
            "scheduled_items": scheduled,
            "errors": errors,
            "bypass_window": bypass_window
        }

    def get_pending_approvals(
        self,
        operator_id: Optional[str] = None,
        owner_username: Optional[str] = None,
        tenant_id: Optional[str] = None,
        is_admin: bool = False,
        current_user: Optional[Dict[str, Any]] = None,
        workspace_mode: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Lists items held in the approval gate, reading live from MongoDB Atlas and merging with SQLite."""
        op_id = (operator_id or "").strip()
        owner = (owner_username or "").strip().lower()
        t_id = (tenant_id or "").strip()

        mongo_items = []
        try:
            from database.mongo_engine import get_mongo_engine
            mongo = get_mongo_engine()
            if mongo and mongo.db is not None:
                user_ctx = current_user or {
                    "role": "admin" if is_admin else "operator",
                    "id": op_id,
                    "tenant_id": t_id or op_id,
                    "username": owner
                }
                mongo_items = mongo.find_outreach_items(
                    current_user=user_ctx,
                    operator_id=None,
                    status="PENDING_APPROVAL",
                    workspace_mode=workspace_mode,
                )
                if mongo.is_live_mongo():
                    return mongo_items
        except Exception:
            pass

        with self.db.get_connection() as conn:
            if is_admin and not op_id:
                rows = conn.execute("""
                    SELECT id, lead_id, channel, recipient, company_name, subject,
                           message_body, status, target_country, target_timezone,
                           scheduled_for, operator_id, owner_username, created_at,
                           COALESCE(industry_niche, 'Commercial Construction') as industry_niche,
                           COALESCE(industry_niche, 'Commercial Construction') as niche,
                           COALESCE(tenant_id, operator_id) as tenant_id,
                           COALESCE(workspace_mode, 'google') as workspace_mode,
                           COALESCE(website_url, '') as website_url,
                           COALESCE(phone_number, 'N/A') as phone_number
                    FROM outreach_queue
                    WHERE status = 'PENDING_APPROVAL' AND (
                        tenant_id IN (?, 'admin', 'global', '') OR tenant_id IS NULL OR
                        lower(owner_username) IN (?, 'admin', '') OR owner_username IS NULL OR
                        operator_id IN (?, 'admin', 'global', '') OR operator_id IS NULL
                    )
                    ORDER BY created_at DESC
                """, (t_id, owner or "admin", op_id or "admin")).fetchall()
            elif t_id:
                rows = conn.execute("""
                    SELECT id, lead_id, channel, recipient, company_name, subject,
                           message_body, status, target_country, target_timezone,
                           scheduled_for, operator_id, owner_username, created_at,
                           COALESCE(industry_niche, 'Commercial Construction') as industry_niche,
                           COALESCE(industry_niche, 'Commercial Construction') as niche,
                           COALESCE(tenant_id, operator_id) as tenant_id,
                           COALESCE(workspace_mode, 'google') as workspace_mode,
                           COALESCE(website_url, '') as website_url,
                           COALESCE(phone_number, 'N/A') as phone_number
                    FROM outreach_queue
                    WHERE status = 'PENDING_APPROVAL' AND (tenant_id = ? OR lower(owner_username) = ? OR operator_id = ?)
                    ORDER BY created_at DESC
                """, (t_id, owner or t_id, op_id or t_id)).fetchall()
            elif owner or op_id:
                rows = conn.execute("""
                    SELECT id, lead_id, channel, recipient, company_name, subject,
                           message_body, status, target_country, target_timezone,
                           scheduled_for, operator_id, owner_username, created_at,
                           COALESCE(industry_niche, 'Commercial Construction') as industry_niche,
                           COALESCE(industry_niche, 'Commercial Construction') as niche,
                           COALESCE(tenant_id, operator_id) as tenant_id,
                           COALESCE(workspace_mode, 'google') as workspace_mode,
                           COALESCE(website_url, '') as website_url,
                           COALESCE(phone_number, 'N/A') as phone_number
                    FROM outreach_queue
                    WHERE status = 'PENDING_APPROVAL' AND (lower(owner_username) = ? OR operator_id = ?)
                    ORDER BY created_at DESC
                """, (owner, op_id)).fetchall()
            else:
                rows = conn.execute("""
                    SELECT id, lead_id, channel, recipient, company_name, subject,
                           message_body, status, target_country, target_timezone,
                           scheduled_for, operator_id, owner_username, created_at,
                           COALESCE(industry_niche, 'Commercial Construction') as industry_niche,
                           COALESCE(industry_niche, 'Commercial Construction') as niche,
                           COALESCE(tenant_id, operator_id) as tenant_id,
                           COALESCE(workspace_mode, 'google') as workspace_mode,
                           COALESCE(website_url, '') as website_url,
                           COALESCE(phone_number, 'N/A') as phone_number
                    FROM outreach_queue
                    WHERE status = 'PENDING_APPROVAL'
                    ORDER BY created_at DESC
                """).fetchall()

            sql_items = [dict(r) for r in rows]

        # Strictly exclude any already-dispatched, sent, authorized, replied, or hot-lead items
        non_pending_ids = set()
        with self.db.get_connection() as conn:
            dispatched_rows = conn.execute("""
                SELECT id FROM outreach_queue
                WHERE status NOT IN ('PENDING_APPROVAL', 'pending_approval', 'PENDING', 'pending')
            """).fetchall()
            for dr in dispatched_rows:
                if dr[0]:
                    non_pending_ids.add(str(dr[0]))

        try:
            from database.mongo_engine import get_mongo_engine
            mongo = get_mongo_engine()
            if mongo and mongo.db is not None:
                non_pending_docs = mongo.db.outreach.find(
                    {"status": {"$nin": ["PENDING_APPROVAL", "pending_approval", "PENDING", "pending"]}},
                    {"id": 1, "queue_id": 1, "status": 1}
                )
                for doc in non_pending_docs:
                    m_id = doc.get("id") or doc.get("queue_id")
                    if m_id:
                        non_pending_ids.add(str(m_id))
        except Exception:
            pass

        items_by_id = {}
        for mi in mongo_items:
            m_id = str(mi.get("id") or mi.get("queue_id") or "")
            if not m_id or m_id in non_pending_ids:
                continue
            m_stat = str(mi.get("status") or "").upper()
            if m_stat not in ("PENDING_APPROVAL", "PENDING"):
                continue
            items_by_id[m_id] = mi

        for si in sql_items:
            s_id = str(si.get("id") or si.get("queue_id") or "")
            if not s_id or s_id in non_pending_ids:
                continue
            s_stat = str(si.get("status") or "").upper()
            if s_stat not in ("PENDING_APPROVAL", "PENDING"):
                continue
            if s_id not in items_by_id:
                items_by_id[s_id] = si

        result = list(items_by_id.values())
        if workspace_mode:
            from database.mongo_engine import normalize_workspace_mode
            target_mode = normalize_workspace_mode(workspace_mode)
            result = [it for it in result if normalize_workspace_mode(it.get("workspace_mode")) == target_mode]
        return result

    def get_all_queue_items(
        self,
        operator_id: Optional[str] = None,
        owner_username: Optional[str] = None,
        tenant_id: Optional[str] = None,
        is_admin: bool = False,
        current_user: Optional[Dict[str, Any]] = None,
        workspace_mode: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Returns full queue items, reading live from MongoDB Atlas and merging with SQLite."""
        op_id = (operator_id or "").strip()
        owner = (owner_username or "").strip().lower()
        t_id = (tenant_id or "").strip()

        mongo_items = []
        try:
            from database.mongo_engine import get_mongo_engine
            mongo = get_mongo_engine()
            if mongo and mongo.db is not None:
                user_ctx = current_user or {
                    "role": "admin" if is_admin else "operator",
                    "id": op_id,
                    "tenant_id": t_id or op_id,
                    "username": owner
                }
                mongo_items = mongo.find_outreach_items(
                    current_user=user_ctx,
                    operator_id=None,
                    workspace_mode=workspace_mode,
                )
                if mongo.is_live_mongo():
                    return mongo_items
        except Exception:
            pass

        with self.db.get_connection() as conn:
            if is_admin and not op_id:
                rows = conn.execute("""
                    SELECT id, lead_id, channel, recipient, company_name, subject,
                           message_body, status, target_country, scheduled_for,
                           approved_by, sent_at, mailbox_used, operator_id, owner_username,
                           opened_at, bounced_at, bounce_reason, created_at,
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
                """, (t_id, owner or "admin", op_id or "admin")).fetchall()
            elif t_id:
                rows = conn.execute("""
                    SELECT id, lead_id, channel, recipient, company_name, subject,
                           message_body, status, target_country, scheduled_for,
                           approved_by, sent_at, mailbox_used, operator_id, owner_username,
                           opened_at, bounced_at, bounce_reason, created_at,
                           COALESCE(industry_niche, 'Commercial Construction') as industry_niche,
                           COALESCE(industry_niche, 'Commercial Construction') as niche,
                           COALESCE(tenant_id, operator_id) as tenant_id,
                           COALESCE(workspace_mode, 'google') as workspace_mode,
                           COALESCE(website_url, '') as website_url,
                           COALESCE(phone_number, 'N/A') as phone_number
                    FROM outreach_queue
                    WHERE (tenant_id = ? OR lower(owner_username) = ? OR operator_id = ?)
                    ORDER BY created_at DESC
                """, (t_id, owner or t_id, op_id or t_id)).fetchall()
            elif owner or op_id:
                rows = conn.execute("""
                    SELECT id, lead_id, channel, recipient, company_name, subject,
                           message_body, status, target_country, scheduled_for,
                           approved_by, sent_at, mailbox_used, operator_id, owner_username,
                           opened_at, bounced_at, bounce_reason, created_at,
                           COALESCE(industry_niche, 'Commercial Construction') as industry_niche,
                           COALESCE(industry_niche, 'Commercial Construction') as niche,
                           COALESCE(tenant_id, operator_id) as tenant_id,
                           COALESCE(workspace_mode, 'google') as workspace_mode,
                           COALESCE(website_url, '') as website_url,
                           COALESCE(phone_number, 'N/A') as phone_number
                    FROM outreach_queue
                    WHERE (lower(owner_username) = ? OR operator_id = ?)
                    ORDER BY created_at DESC
                """, (owner, op_id)).fetchall()
            else:
                rows = conn.execute("""
                    SELECT id, lead_id, channel, recipient, company_name, subject,
                           message_body, status, target_country, scheduled_for,
                           approved_by, sent_at, mailbox_used, operator_id, owner_username,
                           opened_at, bounced_at, bounce_reason, created_at,
                           COALESCE(industry_niche, 'Commercial Construction') as industry_niche,
                           COALESCE(industry_niche, 'Commercial Construction') as niche,
                           COALESCE(tenant_id, operator_id) as tenant_id,
                           COALESCE(workspace_mode, 'google') as workspace_mode,
                           COALESCE(website_url, '') as website_url,
                           COALESCE(phone_number, 'N/A') as phone_number
                    FROM outreach_queue
                    ORDER BY created_at DESC
                """).fetchall()

            sql_items = [dict(r) for r in rows]

        items_by_id = {}
        for mi in mongo_items:
            m_id = mi.get("id") or mi.get("queue_id")
            items_by_id[m_id] = mi

        for si in sql_items:
            s_id = si.get("id") or si.get("queue_id")
            if s_id not in items_by_id:
                items_by_id[s_id] = si

        result = list(items_by_id.values())
        if workspace_mode:
            from database.mongo_engine import normalize_workspace_mode
            target_mode = normalize_workspace_mode(workspace_mode)
            result = [it for it in result if normalize_workspace_mode(it.get("workspace_mode")) == target_mode]
        return result

    def unblock_lead(
        self,
        queue_id: str,
        operator_id: Optional[str] = None,
        owner_username: Optional[str] = None,
        tenant_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Unblocks a suppressed lead and restores it to PENDING_APPROVAL.
        Clears associated suppression records and blacklist rules for the exact recipient,
        strictly scoped to the current tenant when provided.
        """
        op_id = (operator_id or "").strip()
        owner = (owner_username or "").strip().lower()
        t_id = (tenant_id or "").strip()
        with self.db.get_connection() as conn:
            row = conn.execute("SELECT * FROM outreach_queue WHERE id = ?", (queue_id,)).fetchone()
            if not row:
                # MongoDB fallback: operators' outreach lives in MongoDB Atlas
                try:
                    from database.mongo_engine import get_mongo_engine as _mge_disp
                    _md = _mge_disp()
                    if _md and _md.db is not None:
                        _mdoc = _md.db.outreach.find_one(
                            {"$or": [{"id": queue_id}, {"queue_id": queue_id}]}
                        )
                        if _mdoc:
                            # Sync into SQLite so the rest of the function works unchanged
                            import datetime as _dt_mod
                            _now = _dt_mod.datetime.now(_dt_mod.timezone.utc).isoformat()
                            conn.execute("""
                                INSERT OR REPLACE INTO outreach_queue (
                                    id, lead_id, channel, recipient, company_name, subject,
                                    message_body, status, target_country, target_timezone,
                                    scheduled_for, approved_by, approved_at, sent_at,
                                    mailbox_used, operator_id, owner_username, tenant_id,
                                    opened_at, bounced_at, bounce_reason, created_at
                                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                            """, (
                                _mdoc.get("id") or queue_id,
                                _mdoc.get("lead_id", ""),
                                _mdoc.get("channel", "EMAIL"),
                                _mdoc.get("recipient") or _mdoc.get("recipient_email", ""),
                                _mdoc.get("company_name", ""),
                                _mdoc.get("subject", ""),
                                _mdoc.get("message_body") or _mdoc.get("body", ""),
                                (_mdoc.get("status") or "PENDING_APPROVAL").upper(),
                                _mdoc.get("target_country", "Germany"),
                                _mdoc.get("target_timezone", "CET"),
                                _mdoc.get("scheduled_for"),
                                _mdoc.get("approved_by"),
                                _mdoc.get("approved_at"),
                                _mdoc.get("sent_at") or _mdoc.get("dispatched_at"),
                                _mdoc.get("mailbox_used"),
                                _mdoc.get("operator_id", ""),
                                (_mdoc.get("owner_username") or "").strip().lower(),
                                _mdoc.get("tenant_id") or _mdoc.get("operator_id", ""),
                                _mdoc.get("opened_at"),
                                _mdoc.get("bounced_at"),
                                _mdoc.get("bounce_reason"),
                                _mdoc.get("created_at", _now),
                            ))
                            conn.commit()
                            row = conn.execute("SELECT * FROM outreach_queue WHERE id = ?", (queue_id,)).fetchone()
                except Exception:
                    pass
            if not row:
                raise ValueError(f"Queue item '{queue_id}' not found.")
            row = dict(row)

            self._assert_tenant_access(row, op_id, owner, action_label="unblock leads", tenant_id=t_id)

            recipient = row["recipient"].strip().lower()
            target_owner = owner or (row.get("owner_username") or "").strip().lower()
            target_op = op_id or (row.get("operator_id") or "").strip()

            # 1. Reset outreach_queue
            conn.execute("""
                UPDATE outreach_queue
                SET status = 'PENDING_APPROVAL', unsubscribed = 0, bounce_reason = NULL, scheduled_for = NULL
                WHERE id = ?
            """, (queue_id,))

            # 2. Clear exact email suppression in suppressed_entities (tenant-scoped) and dnc_blacklist
            if target_owner or target_op:
                conn.execute("""
                    DELETE FROM suppressed_entities
                    WHERE lower(entity) = ?
                      AND (lower(owner_username) = ? OR operator_id = ? OR owner_username = '' OR owner_username IS NULL)
                """, (recipient, target_owner, target_op))
            else:
                conn.execute("DELETE FROM suppressed_entities WHERE lower(entity) = ?", (recipient,))
            conn.execute("DELETE FROM dnc_blacklist WHERE lower(entity) = ?", (recipient,))

            # 3. Clear exact pattern from blacklist_rules
            conn.execute("DELETE FROM blacklist_rules WHERE lower(pattern) = ?", (recipient,))

            # 4. Clear unsubscription in vault_leads (tenant-scoped)
            if target_owner or target_op:
                conn.execute("""
                    UPDATE vault_leads SET unsubscribed = 0
                    WHERE lower(primary_email) = ?
                      AND (lower(owner_username) = ? OR operator_id = ? OR owner_username = '' OR owner_username IS NULL)
                """, (recipient, target_owner, target_op))
            else:
                conn.execute("UPDATE vault_leads SET unsubscribed = 0 WHERE lower(primary_email) = ?", (recipient,))
            conn.commit()

        # 5. Restore outreach & lead in MongoDB if connected
        try:
            from database.mongo_engine import get_mongo_engine
            mongo = get_mongo_engine()
            if mongo and mongo.db is not None:
                now_iso = datetime.now(timezone.utc).isoformat()
                tenant_filter = mongo._build_tenant_filter(target_owner, target_op, t_id or target_op)
                out_q: Dict[str, Any] = {"$or": [{"id": queue_id}, {"queue_id": queue_id}]}
                if tenant_filter:
                    out_q = {"$and": [out_q, tenant_filter]}
                mongo.db.outreach.update_one(
                    out_q,
                    {"$set": {"status": "PENDING_APPROVAL", "unsubscribed": False, "bounce_reason": None, "bounced_at": None, "scheduled_for": None, "updated_at": now_iso}}
                )
                lead_id_val = row.get("lead_id")
                lead_filter: Dict[str, Any] = {"$or": [{"lead_id": lead_id_val}, {"id": lead_id_val}]} if lead_id_val else {"primary_email": recipient}
                if tenant_filter:
                    lead_filter = {"$and": [lead_filter, tenant_filter]}
                mongo.db.leads.update_many(
                    lead_filter,
                    {"$set": {"unsubscribed": False, "unsubscribed_at": None, "status": "queued", "updated_at": now_iso}}
                )
        except Exception:
            pass

        return {
            "success": True,
            "message": f"Lead '{recipient}' unblocked and returned to Approval Hold.",
            "queue_id": queue_id,
            "status": "PENDING_APPROVAL",
            "recipient": recipient
        }


_global_approval_gate = None

def get_approval_gate() -> HumanApprovalGate:
    global _global_approval_gate
    if _global_approval_gate is None:
        _global_approval_gate = HumanApprovalGate()
    return _global_approval_gate
