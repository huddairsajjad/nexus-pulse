"""
Nexus-Pulse Enterprise Build
Outreach Engine: Inbox Rotator & Daily Quota Manager
Rotates sending mailboxes across domains, enforcing daily caps (40-50 emails/day)
with multi-tenant isolation and automated switching between enrolled SMTP profiles.
"""

import os
import uuid
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional
from database.db_engine import get_db_engine


def detect_mailbox_provider(email_address: str, explicit_provider: Optional[str] = None, smtp_host: str = "") -> str:
    """Normalizes provider to 'google', 'microsoft365', or 'custom_smtp'."""
    p = (explicit_provider or "").strip().lower()
    if p in ("google", "gmail"):
        return "google"
    if p in ("microsoft365", "microsoft", "m365", "office365", "outlook"):
        return "microsoft365"
    if p in ("custom", "custom_smtp", "smtp", "business"):
        return "custom_smtp"
    em = (email_address or "").strip().lower()
    dom = em.split("@")[-1] if "@" in em else ""
    sh = (smtp_host or "").strip().lower()
    if dom in ("gmail.com", "googlemail.com") or "gmail.com" in sh:
        return "google"
    if dom in ("outlook.com", "hotmail.com", "live.com", "msn.com") or "office365" in sh or "outlook." in sh:
        return "microsoft365"
    return "custom_smtp"


def resolve_provider_defaults(
    email_address: str,
    provider: Optional[str] = None,
    smtp_host: str = "",
    smtp_port: Optional[int] = None,
    imap_host: str = "",
    imap_port: Optional[int] = None,
) -> Dict[str, Any]:
    """Resolves smart SMTP/IMAP defaults for Google/Gmail, Microsoft 365, and Custom SMTP domains."""
    email = (email_address or "").strip().lower()
    dom = email.split("@")[-1] if "@" in email else ""
    prov = detect_mailbox_provider(email, provider, smtp_host)

    sh = (smtp_host or "").strip()
    ih = (imap_host or "").strip()
    sp = int(smtp_port or 0)
    ip = int(imap_port or 0)

    if prov == "google":
        sh = sh or "smtp.gmail.com"
        sp = sp or 587
        ih = ih or "imap.gmail.com"
        ip = ip or 993
    elif prov == "microsoft365":
        sh = sh or "smtp.office365.com"
        sp = sp or 587
        ih = ih or "outlook.office365.com"
        ip = ip or 993
    else:
        sh = sh or (f"mail.{dom}" if dom else "")
        sp = sp or 465
        ih = ih or (f"mail.{dom}" if dom else "")
        ip = ip or 993

    return {
        "provider": prov,
        "smtp_host": sh,
        "smtp_port": sp,
        "imap_host": ih,
        "imap_port": ip,
    }


def build_smtp_candidates(email_address: str, provider: Optional[str] = None, primary_host: str = "", primary_port: int = 587) -> List[tuple]:
    """Builds ordered unique (host, port) SMTP fallback candidates for resilient delivery."""
    email = (email_address or "").strip().lower()
    dom = email.split("@")[-1] if "@" in email else ""
    prov = detect_mailbox_provider(email, provider, primary_host)
    candidates: List[tuple] = []

    def _add(h: str, p: int):
        h_c = (h or "").strip()
        if h_c and (h_c, int(p)) not in candidates:
            candidates.append((h_c, int(p)))

    if primary_host:
        _add(primary_host, int(primary_port or 587))
        _add(primary_host, 465 if int(primary_port or 587) != 465 else 587)

    if prov == "google":
        _add("smtp.gmail.com", 587)
        _add("smtp.gmail.com", 465)
    elif prov == "microsoft365":
        _add("smtp.office365.com", 587)
        _add("smtp-mail.outlook.com", 587)
        _add("smtp.office365.com", 465)
    else:
        if dom:
            _add(f"mail.{dom}", 465)
            _add(f"mail.{dom}", 587)
            _add(f"smtp.{dom}", 587)
            _add(f"smtp.{dom}", 465)
        for relay_h, relay_p in (
            ("smtpout.secureserver.net", 465),
            ("smtpout.secureserver.net", 587),
            ("smtp.zoho.com", 465),
            ("smtp.hostinger.com", 465),
            ("smtp.titan.email", 465),
        ):
            _add(relay_h, relay_p)
    return candidates


def build_imap_candidates(email_address: str, provider: Optional[str] = None, primary_host: str = "", primary_port: int = 993) -> List[tuple]:
    """Builds ordered unique (host, port) IMAP SSL fallback candidates for resilient sync."""
    email = (email_address or "").strip().lower()
    dom = email.split("@")[-1] if "@" in email else ""
    prov = detect_mailbox_provider(email, provider, primary_host)
    candidates: List[tuple] = []

    def _add(h: str, p: int):
        h_c = (h or "").strip()
        if h_c and (h_c, int(p)) not in candidates:
            candidates.append((h_c, int(p)))

    if primary_host:
        _add(primary_host, int(primary_port or 993))

    if prov == "google":
        _add("imap.gmail.com", 993)
    elif prov == "microsoft365":
        _add("outlook.office365.com", 993)
        _add("imap-mail.outlook.com", 993)
    else:
        if dom:
            _add(f"mail.{dom}", 993)
            _add(f"imap.{dom}", 993)
        for relay_h in ("imap.secureserver.net", "imap.zoho.com", "imap.hostinger.com", "imap.titan.email"):
            _add(relay_h, 993)
    return candidates


class InboxRotator:
    """
    Manages sending mailboxes, multi-tenant mailbox isolation,
    round-robin load balancing, and auto-switching across daily send limits.
    Zero-seed clean startup: No default mailboxes are populated upon initialization.
    """

    def __init__(self):
        self.db = get_db_engine()
        # Zero-seed policy: Do NOT seed hardcoded default mailboxes upon initialization.

    def _reset_quotas_if_new_day(self, conn) -> None:
        """Resets sent_today counters if wall-clock day has rolled over."""
        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        conn.execute("""
            UPDATE mailbox_rotator
            SET sent_today = 0, last_reset_date = ?
            WHERE last_reset_date != ?
        """, (today_str, today_str))

    def get_next_available_mailbox(
        self,
        operator_id: Optional[str] = None,
        owner_username: Optional[str] = None,
        tenant_id: Optional[str] = None,
        workspace_mode: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Auto-switching load balancer:
        Selects the next active mailbox in the target workspace_mode (or 'all' pool)
        that has not exceeded its daily cap.
        """
        t_id = (tenant_id or "").strip()
        owner = (owner_username or "").strip().lower()
        op_id = (operator_id or "").strip()
        w_mode = (workspace_mode or "").strip().lower() or None

        try:
            from database.mongo_engine import get_mongo_engine
            mongo = get_mongo_engine()
            if mongo and mongo.is_live_mongo():
                user_ctx = {
                    "role": "admin" if owner in ("admin", "h.huddair") else "operator",
                    "id": op_id,
                    "tenant_id": t_id or op_id,
                    "username": owner,
                }
                m_mailboxes = mongo.find_mailboxes(
                    current_user=user_ctx,
                    operator_id=op_id or None,
                    include_secrets=True,
                    workspace_mode=w_mode,
                )
                eligible = [
                    mb for mb in m_mailboxes
                    if int(mb.get("is_active", 1)) == 1 and int(mb.get("sent_today", 0)) < int(mb.get("daily_limit", 45))
                ]
                if not eligible and w_mode:
                    # Also check if user has mode-specific vs unassigned legacy fallback only when mode='google'
                    eligible = []
                eligible.sort(key=lambda m: (0 if (m.get("workspace_mode") or "google") == (w_mode or "google") else 1, int(m.get("sent_today", 0)), str(m.get("email_address", ""))))
                if eligible:
                    return eligible[0]
        except Exception:
            pass

        with self.db.get_connection() as conn:
            self._reset_quotas_if_new_day(conn)

            query = """
                SELECT id, email_address, display_name, domain, daily_limit, sent_today,
                       operator_id, owner_username, smtp_host, smtp_port, smtp_username, smtp_password,
                       imap_host, imap_port, imap_username, imap_password,
                       COALESCE(webhook_url, '') as webhook_url,
                       COALESCE(tenant_id, operator_id) as tenant_id,
                       COALESCE(provider, 'gmail') as provider,
                       COALESCE(workspace_mode, 'google') as workspace_mode
                FROM mailbox_rotator
                WHERE is_active = 1 AND sent_today < daily_limit
            """
            params: List[Any] = []
            if t_id or owner or op_id:
                query += " AND (tenant_id = ? OR lower(owner_username) = ? OR operator_id = ?)"
                params.extend([t_id or op_id, owner or t_id, op_id or t_id])
            if w_mode:
                query += " AND (lower(COALESCE(workspace_mode, 'google')) = ? OR lower(COALESCE(workspace_mode, 'google')) = 'all')"
                params.append(w_mode)

            query += " ORDER BY CASE WHEN lower(COALESCE(workspace_mode, 'google')) = ? THEN 0 ELSE 1 END, sent_today ASC, email_address ASC LIMIT 1"
            params.append(w_mode or "google")
            row = conn.execute(query, params).fetchone()

            if row:
                return dict(row)

            # If not found in SQLite, check MongoDB Atlas directly and sync to SQLite
            try:
                from database.mongo_engine import get_mongo_engine
                mongo = get_mongo_engine()
                if mongo and mongo.db is not None:
                    user_ctx = {
                        "role": "admin" if (owner == "admin" or op_id == "admin") else "operator",
                        "id": op_id,
                        "tenant_id": t_id or op_id,
                        "username": owner
                    }
                    m_mailboxes = mongo.find_mailboxes(current_user=user_ctx, operator_id=op_id if op_id else None)
                    for mb in m_mailboxes:
                        if mb.get("is_active", 1) and mb.get("sent_today", 0) < mb.get("daily_limit", 45):
                            # Sync this mailbox to SQLite
                            today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                            conn.execute("""
                                INSERT OR REPLACE INTO mailbox_rotator (
                                    id, email_address, display_name, domain, daily_limit, sent_today,
                                    last_reset_date, is_active, operator_id, owner_username, tenant_id,
                                    smtp_host, smtp_port, smtp_username, smtp_password,
                                    imap_host, imap_port, imap_username, imap_password, webhook_url
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """, (
                                mb["id"], mb["email_address"], mb.get("display_name", mb["email_address"]),
                                mb.get("domain", mb["email_address"].split("@")[-1]),
                                int(mb.get("daily_limit", 45)), int(mb.get("sent_today", 0)),
                                today_str, int(mb.get("is_active", 1)),
                                mb.get("operator_id", op_id), mb.get("owner_username", owner),
                                mb.get("tenant_id", t_id or op_id),
                                mb.get("smtp_host", ""), int(mb.get("smtp_port", 587)),
                                mb.get("smtp_username", ""), mb.get("smtp_password", ""),
                                mb.get("imap_host", ""), int(mb.get("imap_port", 993)),
                                mb.get("imap_username", ""), mb.get("imap_password", ""),
                                mb.get("webhook_url", "")
                            ))
                            conn.commit()
                            return mb
            except Exception:
                pass

            return None

    def record_email_dispatched(
        self,
        mailbox_id_or_email: str,
        operator_id: Optional[str] = None,
        owner_username: Optional[str] = None,
        conn=None,
        tenant_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Increments sent_today count for the used mailbox (SQLite + MongoDB),
        strictly scoped to the current user/tenant when provided.
        """
        owner = (owner_username or "").strip().lower()
        op_id = (operator_id or "").strip()
        t_id = (tenant_id or op_id or owner or "").strip()
        updated_mb: Optional[Dict[str, Any]] = None

        def _do_update(active_conn) -> Optional[Dict[str, Any]]:
            self._reset_quotas_if_new_day(active_conn)
            if owner or op_id:
                active_conn.execute("""
                    UPDATE mailbox_rotator
                    SET sent_today = sent_today + 1
                    WHERE (id = ? OR lower(email_address) = lower(?))
                      AND (
                          lower(owner_username) = ?
                          OR operator_id = ?
                          OR ((owner_username IS NULL OR owner_username = '') AND (operator_id IS NULL OR operator_id = ''))
                      )
                """, (mailbox_id_or_email, mailbox_id_or_email, owner, op_id))
                row = active_conn.execute("""
                    SELECT id, email_address, sent_today, daily_limit, operator_id, owner_username
                    FROM mailbox_rotator
                    WHERE (id = ? OR lower(email_address) = lower(?))
                      AND (
                          lower(owner_username) = ?
                          OR operator_id = ?
                          OR ((owner_username IS NULL OR owner_username = '') AND (operator_id IS NULL OR operator_id = ''))
                      )
                    LIMIT 1
                """, (mailbox_id_or_email, mailbox_id_or_email, owner, op_id)).fetchone()
            else:
                active_conn.execute("""
                    UPDATE mailbox_rotator
                    SET sent_today = sent_today + 1
                    WHERE id = ? OR lower(email_address) = lower(?)
                """, (mailbox_id_or_email, mailbox_id_or_email))
                row = active_conn.execute("""
                    SELECT id, email_address, sent_today, daily_limit, operator_id, owner_username
                    FROM mailbox_rotator
                    WHERE id = ? OR lower(email_address) = lower(?)
                    LIMIT 1
                """, (mailbox_id_or_email, mailbox_id_or_email)).fetchone()
            return dict(row) if row else None

        if conn is not None:
            updated_mb = _do_update(conn)
        else:
            with self.db.get_connection() as owned_conn:
                updated_mb = _do_update(owned_conn)
                owned_conn.commit()

        try:
            from database.mongo_engine import get_mongo_engine
            mongo = get_mongo_engine()
            if mongo and mongo.db is not None:
                is_email = "@" in str(mailbox_id_or_email)
                use_mongo_inc = mongo.is_live_mongo() or not updated_mb
                mongo.increment_mailbox_sent_today(
                    mailbox_id=None if is_email else (updated_mb["id"] if updated_mb else mailbox_id_or_email),
                    email_address=updated_mb["email_address"] if updated_mb else (mailbox_id_or_email if is_email else ""),
                    owner_username=owner or ((updated_mb or {}).get("owner_username") or "").strip().lower(),
                    operator_id=op_id or ((updated_mb or {}).get("operator_id") or "").strip(),
                    sent_today=None if use_mongo_inc else updated_mb["sent_today"],
                    daily_limit=(updated_mb or {}).get("daily_limit"),
                    tenant_id=t_id,
                )
        except Exception:
            pass

        return updated_mb

    def get_all_mailboxes_status(
        self,
        operator_id: Optional[str] = None,
        owner_username: Optional[str] = None,
        tenant_id: Optional[str] = None,
        is_admin: bool = False,
        current_user: Optional[Dict[str, Any]] = None,
        workspace_mode: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Returns live statistics across enrolled sending inboxes scoped by tenant & workspace_mode.
        """
        t_id = (tenant_id or "").strip()
        owner = (owner_username or "").strip().lower()
        op_id = (operator_id or "").strip()
        w_mode = (workspace_mode or "").strip().lower() or None

        mongo_mailboxes = []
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
                mongo_mailboxes = mongo.find_mailboxes(
                    current_user=user_ctx,
                    operator_id=None,
                    include_secrets=False,
                    workspace_mode=w_mode,
                )
                if mongo.is_live_mongo():
                    return sorted(mongo_mailboxes, key=lambda x: (x.get("domain", ""), x.get("email_address", "")))
        except Exception:
            pass

        with self.db.get_connection() as conn:
            self._reset_quotas_if_new_day(conn)

            query = """
                SELECT id, email_address, display_name, domain, daily_limit, sent_today,
                       (daily_limit - sent_today) as remaining_quota, is_active,
                       operator_id, owner_username,
                       COALESCE(smtp_host, '') as smtp_host,
                       COALESCE(smtp_port, 587) as smtp_port,
                       COALESCE(smtp_username, '') as smtp_username,
                       COALESCE(smtp_password, '') as smtp_password,
                       COALESCE(imap_host, '') as imap_host,
                       COALESCE(imap_port, 993) as imap_port,
                       COALESCE(imap_username, '') as imap_username,
                       COALESCE(imap_password, '') as imap_password,
                       COALESCE(webhook_url, '') as webhook_url,
                       COALESCE(tenant_id, operator_id) as tenant_id,
                       COALESCE(provider, 'gmail') as provider,
                       COALESCE(workspace_mode, 'google') as workspace_mode
                FROM mailbox_rotator
            """
            params: List[Any] = []
            if is_admin and not op_id:
                query += """ WHERE (
                    tenant_id IN (?, 'admin', 'global', '') OR tenant_id IS NULL OR
                    lower(owner_username) IN (?, 'admin', '') OR owner_username IS NULL OR
                    operator_id IN (?, 'admin', 'global', '') OR operator_id IS NULL
                )"""
                params.extend([t_id or "admin", owner or "admin", op_id or "admin"])
            elif t_id or owner or op_id:
                query += " WHERE (tenant_id = ? OR lower(owner_username) = ? OR operator_id = ?)"
                params.extend([t_id or op_id, owner or t_id, op_id or t_id])

            query += " ORDER BY domain ASC, email_address ASC"
            rows = conn.execute(query, params).fetchall()
            sql_mailboxes = [dict(r) for r in rows]

            # Sync any MongoDB mailboxes into SQLite if missing
            today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            for mb in mongo_mailboxes:
                mb_id = mb.get("id") or mb.get("mailbox_id")
                mb_email = (mb.get("email_address") or "").strip().lower()
                if not any(smb["id"] == mb_id or smb["email_address"].lower() == mb_email for smb in sql_mailboxes):
                    try:
                        conn.execute("""
                            INSERT OR REPLACE INTO mailbox_rotator (
                                id, email_address, display_name, domain, daily_limit, sent_today,
                                last_reset_date, is_active, operator_id, owner_username, tenant_id,
                                smtp_host, smtp_port, smtp_username, smtp_password,
                                imap_host, imap_port, imap_username, imap_password, webhook_url
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """, (
                            mb_id, mb_email, mb.get("display_name", mb_email.split("@")[0]),
                            mb.get("domain", mb_email.split("@")[-1]),
                            int(mb.get("daily_limit", 45)), int(mb.get("sent_today", 0)),
                            today_str, int(mb.get("is_active", 1)),
                            mb.get("operator_id", op_id), mb.get("owner_username", owner),
                            mb.get("tenant_id", t_id or op_id),
                            mb.get("smtp_host", ""), int(mb.get("smtp_port", 587)),
                            mb.get("smtp_username", ""), mb.get("smtp_password", ""),
                            mb.get("imap_host", ""), int(mb.get("imap_port", 993)),
                            mb.get("imap_username", ""), mb.get("imap_password", ""),
                            mb.get("webhook_url", "")
                        ))
                        conn.commit()
                    except Exception:
                        pass

        mb_by_key = {}
        for mmb in mongo_mailboxes:
            m_id = mmb.get("id") or mmb.get("mailbox_id")
            mb_by_key[m_id] = mmb
            mb_by_key[mmb["email_address"].lower()] = mmb

        for smb in sql_mailboxes:
            s_id = smb["id"]
            s_email = smb["email_address"].lower()
            if s_id in mb_by_key:
                mb_by_key[s_id].update(smb)
            elif s_email in mb_by_key:
                mb_by_key[s_email].update(smb)
            else:
                mb_by_key[s_id] = smb

        final_mb = []
        seen = set()
        for mb in list(mb_by_key.values()):
            k = mb.get("id") or mb.get("email_address")
            if k not in seen:
                seen.add(k)
                if w_mode:
                    mb_mode = (mb.get("workspace_mode") or "google").strip().lower()
                    if mb_mode not in (w_mode, "all"):
                        continue
                safe_mb = dict(mb)
                safe_mb["has_smtp_password"] = bool(safe_mb.get("smtp_password"))
                safe_mb["has_imap_password"] = bool(safe_mb.get("imap_password"))
                safe_mb["smtp_password"] = ""
                safe_mb["imap_password"] = ""
                final_mb.append(safe_mb)

        return sorted(final_mb, key=lambda x: (x.get("domain", ""), x.get("email_address", "")))

    def enroll_mailbox(
        self,
        email_address: str,
        display_name: str,
        domain: Optional[str] = None,
        daily_limit: int = 45,
        operator_id: Optional[str] = None,
        owner_username: Optional[str] = None,
        smtp_host: str = "",
        smtp_port: int = 587,
        smtp_username: str = "",
        smtp_password: str = "",
        imap_host: str = "",
        imap_port: int = 993,
        imap_username: str = "",
        imap_password: str = "",
        webhook_url: str = "",
        tenant_id: Optional[str] = None,
        provider: Optional[str] = None,
        workspace_mode: str = "google",
    ) -> Dict[str, Any]:
        """Enrolls a new multi-provider SMTP/IMAP mailbox profile bound to tenant_id, operator, and workspace_mode."""
        email = email_address.strip().lower()
        if not email or "@" not in email:
            raise ValueError("Valid email address is required.")

        dom = (domain or email.split("@")[-1]).strip().lower()
        mb_id = str(uuid.uuid4())
        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        owner = (owner_username or "").strip().lower()
        t_id = (tenant_id or operator_id or owner or "").strip()
        w_mode = (workspace_mode or "google").strip().lower()
        if w_mode not in ("google", "bluebook", "linkedin", "all"):
            w_mode = "google"

        prov_defs = resolve_provider_defaults(
            email_address=email,
            provider=provider,
            smtp_host=smtp_host,
            smtp_port=smtp_port,
            imap_host=imap_host,
            imap_port=imap_port,
        )
        eff_provider = prov_defs["provider"]
        eff_smtp_host = prov_defs["smtp_host"]
        eff_smtp_port = int(prov_defs["smtp_port"] or 587)
        eff_smtp_user = smtp_username.strip() or email
        eff_imap_host = prov_defs["imap_host"]
        eff_imap_port = int(prov_defs["imap_port"] or 993)
        eff_imap_user = imap_username.strip() or eff_smtp_user or email
        eff_imap_pwd = imap_password or smtp_password

        with self.db.get_connection() as conn:
            if t_id or operator_id or owner:
                existing = conn.execute(
                    """SELECT id FROM mailbox_rotator
                       WHERE lower(email_address) = ?
                         AND (tenant_id = ? OR operator_id = ? OR lower(owner_username) = ?)""",
                    (email, t_id, operator_id or "", owner),
                ).fetchone()
            else:
                existing = conn.execute("SELECT id FROM mailbox_rotator WHERE lower(email_address) = ?", (email,)).fetchone()
            if existing:
                raise ValueError(f"Mailbox '{email}' is already registered in the rotator.")

            conn.execute("""
                INSERT INTO mailbox_rotator (
                    id, email_address, display_name, domain, daily_limit, sent_today,
                    last_reset_date, is_active, operator_id, owner_username, tenant_id,
                    smtp_host, smtp_port, smtp_username, smtp_password,
                    imap_host, imap_port, imap_username, imap_password,
                    webhook_url, provider, workspace_mode
                ) VALUES (?, ?, ?, ?, ?, 0, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                mb_id, email, display_name.strip(), dom, daily_limit, today_str,
                operator_id, owner, t_id,
                eff_smtp_host, eff_smtp_port, eff_smtp_user, smtp_password,
                eff_imap_host, eff_imap_port, eff_imap_user, eff_imap_pwd,
                webhook_url.strip(), eff_provider, w_mode
            ))
            conn.commit()

        # Persist full mailbox config + SMTP/IMAP credentials to MongoDB mailboxes collection
        try:
            from database.mongo_engine import get_mongo_engine
            mongo = get_mongo_engine()
            if mongo and mongo.db is not None:
                mongo.db.mailboxes.update_one(
                    {"$or": [{"mailbox_id": mb_id}, {"id": mb_id}]},
                    {"$set": {
                        "id": mb_id,
                        "mailbox_id": mb_id,
                        "tenant_id": t_id,
                        "email_address": email,
                        "display_name": display_name.strip(),
                        "domain": dom,
                        "daily_limit": daily_limit,
                        "sent_today": 0,
                        "last_reset_date": today_str,
                        "is_active": 1,
                        "operator_id": operator_id,
                        "owner_username": owner,
                        "provider": eff_provider,
                        "workspace_mode": w_mode,
                        "smtp_host": eff_smtp_host,
                        "smtp_port": eff_smtp_port,
                        "smtp_username": eff_smtp_user,
                        "smtp_password": smtp_password,
                        "imap_host": eff_imap_host,
                        "imap_port": eff_imap_port,
                        "imap_username": eff_imap_user,
                        "imap_password": eff_imap_pwd,
                        "webhook_url": webhook_url.strip(),
                        "created_at": datetime.now(timezone.utc).isoformat()
                    }},
                    upsert=True
                )
        except Exception:
            pass

        return {
            "id": mb_id,
            "tenant_id": t_id,
            "email_address": email,
            "display_name": display_name.strip(),
            "domain": dom,
            "daily_limit": daily_limit,
            "operator_id": operator_id,
            "owner_username": owner,
            "provider": eff_provider,
            "workspace_mode": w_mode,
            "smtp_host": eff_smtp_host,
            "smtp_port": eff_smtp_port,
            "imap_host": eff_imap_host,
            "imap_port": eff_imap_port,
            "webhook_url": webhook_url.strip()
        }

    def seed_test_mailboxes_for_tests(self, operator_id: Optional[str] = None) -> None:
        """Explicit fixture helper strictly for automated unit tests."""
        is_test_env = bool(
            os.getenv("PYTEST_CURRENT_TEST") or
            os.getenv("NEXUS_TEST_MODE") or
            os.getenv("TESTING")
        )
        if not is_test_env:
            # Strictly prohibited in production to guarantee zero dummy data
            return

        test_mailboxes = [
            ("test-alpha@outreach-test.io", "Test Sender Alpha", "outreach-test.io", 45),
            ("test-beta@outreach-test.io", "Test Sender Beta", "outreach-test.io", 45)
        ]
        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        with self.db.get_connection() as conn:
            for email, name, domain, limit in test_mailboxes:
                existing = conn.execute("SELECT id FROM mailbox_rotator WHERE email_address = ?", (email,)).fetchone()
                if not existing:
                    mb_id = str(uuid.uuid4())
                    conn.execute("""
                        INSERT INTO mailbox_rotator (
                            id, email_address, display_name, domain, daily_limit, sent_today,
                            last_reset_date, is_active, operator_id,
                            smtp_host, smtp_port, smtp_username, smtp_password
                        ) VALUES (?, ?, ?, ?, ?, 0, ?, 1, ?, 'smtp.gmail.com', 587, ?, 'test-app-password')
                    """, (mb_id, email, name, domain, limit, today_str, operator_id, email))
                else:
                    conn.execute("""
                        UPDATE mailbox_rotator
                        SET smtp_host = 'smtp.gmail.com', smtp_port = 587,
                            smtp_username = ?, smtp_password = 'test-app-password'
                        WHERE email_address = ?
                    """, (email, email))
            conn.commit()


_global_inbox_rotator = None

def get_inbox_rotator() -> InboxRotator:
    global _global_inbox_rotator
    if _global_inbox_rotator is None:
        _global_inbox_rotator = InboxRotator()
    return _global_inbox_rotator
