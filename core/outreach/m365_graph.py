"""
Nexus-Pulse Enterprise Build
Microsoft 365 HTTPS (Port 443) Transport & Reply Sync Client

Solves outbound SMTP port 587 blocking and Microsoft 365 Basic Auth deprecation
by operating purely over HTTPS (Port 443):
  1. Microsoft Graph REST API v1.0 (OAuth2 Bearer token / Refresh token / Client Credentials / ROPC)
  2. Microsoft Exchange Web Services (EWS) over HTTPS Port 443 as zero-config fallback

Persists updated OAuth tokens and transport diagnostics directly in MongoDB mailboxes.
Does NOT depend on or invoke Google Apps Script Webhooks.
"""

import base64
import html as _html
import logging
import os
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import httpx

logger = logging.getLogger(__name__)

M365_GRAPH_BASE = "https://graph.microsoft.com/v1.0"
M365_LOGIN_BASE = "https://login.microsoftonline.com"
M365_EWS_ENDPOINT = "https://outlook.office365.com/EWS/Exchange.asmx"
M365_PUBLIC_CLIENT_ID = os.getenv("M365_CLIENT_ID", "").strip()
M365_GRAPH_SCOPE = "https://graph.microsoft.com/Mail.Send https://graph.microsoft.com/Mail.Read offline_access"


def _strip_html_to_text(raw_html: str) -> str:
    txt = re.sub(r"<style[^>]*>.*?</style>", " ", raw_html or "", flags=re.IGNORECASE | re.DOTALL)
    txt = re.sub(r"<script[^>]*>.*?</script>", " ", txt, flags=re.IGNORECASE | re.DOTALL)
    txt = re.sub(r"<br\s*/?>|</p>|</div>|</tr>|</li>", "\n", txt, flags=re.IGNORECASE)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = _html.unescape(txt)
    txt = re.sub(r"[ \t]+", " ", txt)
    txt = re.sub(r"\n{3,}", "\n\n", txt)
    return txt.strip()


def _parse_iso_expiry(val: Any) -> Optional[datetime]:
    if not val:
        return None
    if isinstance(val, datetime):
        return val if val.tzinfo else val.replace(tzinfo=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def classify_entra_error(raw_err: str) -> Tuple[str, str]:
    """Classifies Microsoft Entra / Graph errors into structured category and clear user message."""
    low = (raw_err or "").lower()
    if any(k in low for k in ("aadsts50076", "aadsts50079", "aadsts50158", "multi-factor", "mfa")):
        return (
            "MFA_REQUIRED",
            "Microsoft 365 requires MFA for this account. Click 'Connect Microsoft 365 (OAuth)' in Mailbox Settings to authorize over HTTPS 443 without an App Password.",
        )
    if any(k in low for k in ("aadsts50126", "invalid_grant", "bad username or password", "logon failure")):
        return (
            "AUTH_FAILED",
            "Microsoft 365 rejected the email or password (invalid credentials). Verify password or use Connect Microsoft 365 OAuth.",
        )
    if any(k in low for k in ("aadsts53003", "conditional access", "security defaults", "basic auth", "aadsts50053")):
        return (
            "TENANT_POLICY_BLOCKED",
            "Microsoft 365 tenant Conditional Access / Security Defaults blocked password login. Authorize via Connect Microsoft 365 (OAuth 443) or configure M365 Client Credentials.",
        )
    if any(k in low for k in ("first party", "aadsts65002", "aadsts700016", "aadsts7000218", "unauthorized_client", "invalid_client", "consent")):
        return (
            "OAUTH_APP_CONFIG",
            "Microsoft Graph OAuth client consent is not enabled for this server. Trying Email + Password (EWS/Outlook IMAP/SMTP) and platform relay automatically.",
        )
    if any(k in low for k in ("timed out", "connecttimeout", "connecterror", "connection refused", "network is unreachable")):
        return (
            "HTTPS_NETWORK_BLOCKED",
            f"HTTPS Port 443 request to Microsoft 365 could not connect: {raw_err}",
        )
    return ("M365_ERROR", raw_err or "Microsoft 365 HTTPS request failed.")


M365_CONSUMER_DOMAINS = {"outlook.com", "hotmail.com", "live.com", "msn.com"}


def resolve_m365_tenant(mb: Optional[Dict[str, Any]] = None, email_address: str = "") -> str:
    """
    Resolves Microsoft Identity tenant endpoint:
      - Uses explicit per-mailbox or env tenant_id when set.
      - Uses 'consumers' for @outlook.com / @hotmail.com / @live.com / @msn.com.
      - Uses 'common' otherwise (works for both organizational and personal Microsoft accounts).
    """
    mb_d = mb if isinstance(mb, dict) else {}
    explicit = (
        (mb_d.get("oauth_tenant_id") or "")
        or (mb_d.get("m365_tenant_id") or "")
        or os.getenv("M365_TENANT_ID", "")
    ).strip()
    if explicit:
        return explicit
    em = (email_address or mb_d.get("email_address") or mb_d.get("smtp_username") or "").strip().lower()
    dom = em.split("@")[-1] if "@" in em else ""
    if dom in M365_CONSUMER_DOMAINS:
        return "consumers"
    return "common"


def resolve_m365_defaults(
    email_address: str = "",
    existing_mb: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Returns effective Microsoft 365 / Azure OAuth defaults (non-secret client/tenant + status)
    using saved mailbox settings first, then environment variables (M365_CLIENT_ID / M365_TENANT_ID),
    and finally domain-aware 'consumers' vs 'common' tenant resolution.
    """
    mb_d = existing_mb if isinstance(existing_mb, dict) else {}
    eff_client_id = (
        (mb_d.get("oauth_client_id") or "")
        or (mb_d.get("m365_client_id") or "")
        or os.getenv("M365_CLIENT_ID", "")
        or M365_PUBLIC_CLIENT_ID
    ).strip()
    eff_tenant_id = resolve_m365_tenant(mb_d, email_address)
    has_secret = bool(
        (mb_d.get("has_oauth_client_secret"))
        or (mb_d.get("oauth_client_secret") or "").strip()
        or (mb_d.get("m365_client_secret") or "").strip()
        or os.getenv("M365_CLIENT_SECRET", "").strip()
    )
    return {
        "oauth_client_id": eff_client_id,
        "oauth_tenant_id": eff_tenant_id,
        "has_oauth_client_secret": has_secret,
        "m365_oauth_configured": bool(eff_client_id),
        "oauth_source": (
            "mailbox"
            if (mb_d.get("oauth_client_id") or mb_d.get("m365_client_id"))
            else ("env" if (os.getenv("M365_CLIENT_ID", "").strip() or M365_PUBLIC_CLIENT_ID) else "none")
        ),
    }


def acquire_m365_token(mb: Dict[str, Any], client: Optional[httpx.Client] = None) -> Dict[str, Any]:
    """
    Acquires a valid Microsoft Graph Bearer access_token purely over HTTPS (Port 443).
    Priority order:
      1. Cached valid oauth_access_token (with >120s remaining lifetime)
      2. Refresh token grant using oauth_refresh_token
      3. Client Credentials grant (per-mailbox or env M365_CLIENT_ID / M365_CLIENT_SECRET)
      4. OAuth2 ROPC password grant (email + password over HTTPS 443 when tenant allows)
    Returns dict: {ok, access_token, auth_mode, token_updates, error_category, detail}
    """
    email_addr = (mb.get("email_address") or mb.get("smtp_username") or "").strip().lower()
    password = (mb.get("smtp_password") or mb.get("imap_password") or "").strip()
    cached_tok = (mb.get("oauth_access_token") or "").strip()
    refresh_tok = (mb.get("oauth_refresh_token") or "").strip()
    expires_dt = _parse_iso_expiry(mb.get("oauth_expires_at"))
    tenant_id = resolve_m365_tenant(mb, email_addr)
    client_id = (
        mb.get("oauth_client_id")
        or mb.get("m365_client_id")
        or os.getenv("M365_CLIENT_ID", "").strip()
        or M365_PUBLIC_CLIENT_ID
    )
    client_secret = (
        mb.get("oauth_client_secret")
        or mb.get("m365_client_secret")
        or os.getenv("M365_CLIENT_SECRET", "").strip()
    )

    now = datetime.now(timezone.utc)
    if cached_tok and (expires_dt is None or expires_dt > now + timedelta(seconds=120)):
        return {
            "ok": True,
            "access_token": cached_tok,
            "auth_mode": mb.get("m365_auth_mode") or "GRAPH_OAUTH",
            "token_updates": {},
            "detail": "Using active Microsoft Graph OAuth token",
        }

    own_client = client is None
    hcl = client or httpx.Client(timeout=12.0, follow_redirects=True)
    last_err = ""
    try:
        token_url = f"{M365_LOGIN_BASE}/{urllib.parse.quote(tenant_id)}/oauth2/v2.0/token"

        # 2. Refresh token flow
        if refresh_tok:
            data: Dict[str, str] = {
                "client_id": client_id,
                "grant_type": "refresh_token",
                "refresh_token": refresh_tok,
                "scope": M365_GRAPH_SCOPE,
            }
            if client_secret:
                data["client_secret"] = client_secret
            resp = hcl.post(token_url, data=data)
            if resp.status_code == 200:
                payload = resp.json()
                acc = payload.get("access_token", "")
                if acc:
                    new_exp = (now + timedelta(seconds=int(payload.get("expires_in", 3600)))).isoformat()
                    updates = {
                        "oauth_access_token": acc,
                        "oauth_refresh_token": payload.get("refresh_token") or refresh_tok,
                        "oauth_expires_at": new_exp,
                        "m365_auth_mode": "GRAPH_OAUTH",
                    }
                    return {"ok": True, "access_token": acc, "auth_mode": "GRAPH_OAUTH", "token_updates": updates, "detail": "Refreshed Microsoft Graph OAuth token"}
            last_err = resp.text[:400]

        # 3. Client Credentials (daemon / app-only Graph API)
        if client_id and client_secret and tenant_id not in ("common", "organizations", "consumers"):
            resp = hcl.post(
                token_url,
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "grant_type": "client_credentials",
                    "scope": "https://graph.microsoft.com/.default",
                },
            )
            if resp.status_code == 200:
                payload = resp.json()
                acc = payload.get("access_token", "")
                if acc:
                    new_exp = (now + timedelta(seconds=int(payload.get("expires_in", 3600)))).isoformat()
                    updates = {
                        "oauth_access_token": acc,
                        "oauth_expires_at": new_exp,
                        "m365_auth_mode": "GRAPH_APP_ONLY",
                    }
                    return {"ok": True, "access_token": acc, "auth_mode": "GRAPH_APP_ONLY", "token_updates": updates, "detail": "Acquired Graph App-Only token over HTTPS 443"}
            last_err = resp.text[:400]

        # 4. ROPC (email + password -> Microsoft Identity HTTPS 443 when client_id is configured)
        if email_addr and password and client_id:
            ropc_data: Dict[str, str] = {
                "client_id": client_id,
                "grant_type": "password",
                "username": email_addr,
                "password": password,
                "scope": M365_GRAPH_SCOPE,
            }
            if client_secret:
                ropc_data["client_secret"] = client_secret
            resp = hcl.post(token_url, data=ropc_data)
            if resp.status_code == 200:
                payload = resp.json()
                acc = payload.get("access_token", "")
                if acc:
                    new_exp = (now + timedelta(seconds=int(payload.get("expires_in", 3600)))).isoformat()
                    updates = {
                        "oauth_access_token": acc,
                        "oauth_refresh_token": payload.get("refresh_token", ""),
                        "oauth_expires_at": new_exp,
                        "m365_auth_mode": "GRAPH_ROPC_OAUTH",
                    }
                    return {"ok": True, "access_token": acc, "auth_mode": "GRAPH_ROPC_OAUTH", "token_updates": updates, "detail": "Acquired Microsoft Graph token over HTTPS 443"}
            last_err = resp.text[:400]
    except Exception as exc:
        last_err = f"{type(exc).__name__}: {str(exc)}"
    finally:
        if own_client:
            hcl.close()

    cat, msg = classify_entra_error(last_err or "Missing Microsoft 365 credentials or OAuth authorization.")
    return {"ok": False, "access_token": "", "auth_mode": "", "token_updates": {}, "error_category": cat, "detail": msg}


def _persist_mailbox_updates(mailbox_id: Optional[str], updates: Dict[str, Any]) -> None:
    if not mailbox_id or not updates:
        return
    try:
        from database.mongo_engine import get_mongo_engine
        mongo = get_mongo_engine()
        if mongo and mongo.db is not None:
            mongo.db.mailboxes.update_one(
                {"$or": [{"id": mailbox_id}, {"mailbox_id": mailbox_id}]},
                {"$set": {**updates, "updated_at": datetime.now(timezone.utc).isoformat()}},
            )
    except Exception:
        pass


def _ews_headers_and_auth(mb: Dict[str, Any], access_token: str = "") -> Tuple[Dict[str, str], Optional[Tuple[str, str]]]:
    headers = {"Content-Type": "text/xml; charset=utf-8"}
    if access_token:
        headers["Authorization"] = f"Bearer {access_token}"
        return headers, None
    user = (mb.get("smtp_username") or mb.get("email_address") or "").strip()
    pwd = (mb.get("smtp_password") or mb.get("imap_password") or "").strip()
    if user and pwd:
        return headers, (user, pwd)
    return headers, None


def _ews_test_connection(mb: Dict[str, Any], client: httpx.Client, access_token: str = "") -> Dict[str, Any]:
    headers, basic_auth = _ews_headers_and_auth(mb, access_token)
    if not access_token and not basic_auth:
        return {"ok": False, "transport": "M365_EWS_443", "error_category": "AUTH_FAILED", "detail": "Missing Microsoft 365 password or OAuth token."}

    soap = """<?xml version="1.0" encoding="utf-8"?>
<soap:Envelope xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
               xmlns:m="http://schemas.microsoft.com/exchange/services/2006/messages"
               xmlns:t="http://schemas.microsoft.com/exchange/services/2006/types"
               xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Header>
    <t:RequestServerVersion Version="Exchange2016" />
  </soap:Header>
  <soap:Body>
    <m:GetFolder>
      <m:FolderShape><t:BaseShape>IdOnly</t:BaseShape></m:FolderShape>
      <m:FolderIds><t:DistinguishedFolderId Id="inbox" /></m:FolderIds>
    </m:GetFolder>
  </soap:Body>
</soap:Envelope>"""
    try:
        resp = client.post(M365_EWS_ENDPOINT, content=soap.encode("utf-8"), headers=headers, auth=basic_auth)
        if resp.status_code == 200 and ("ResponseClass=\"Success\"" in resp.text or "NoError" in resp.text):
            return {"ok": True, "transport": "M365_EWS_443", "detail": "Authenticated via Exchange Web Services HTTPS (Port 443)"}
        if resp.status_code in (401, 403):
            return {
                "ok": False,
                "transport": "M365_EWS_443",
                "error_category": "BASIC_AUTH_DISABLED",
                "detail": "Microsoft 365 EWS rejected password auth (Basic Auth disabled or invalid password). Authorize via Connect Microsoft 365 OAuth (Port 443).",
            }
        return {"ok": False, "transport": "M365_EWS_443", "error_category": "M365_ERROR", "detail": f"EWS HTTP {resp.status_code}: {resp.text[:200]}"}
    except Exception as exc:
        cat, msg = classify_entra_error(f"{type(exc).__name__}: {str(exc)}")
        return {"ok": False, "transport": "M365_EWS_443", "error_category": cat, "detail": msg}


def _ews_send_mail(
    mb: Dict[str, Any],
    to_email: str,
    subject: str,
    body_text: str,
    reply_to: str = "",
    client: Optional[httpx.Client] = None,
) -> Dict[str, Any]:
    own = client is None
    hcl = client or httpx.Client(timeout=15.0, follow_redirects=True)
    try:
        headers, basic_auth = _ews_headers_and_auth(mb)
        if not basic_auth:
            return {"ok": False, "transport": "M365_EWS_443", "error_category": "AUTH_FAILED", "detail": "Missing Microsoft 365 password for EWS HTTPS 443."}
        subj_xml = _html.escape(subject or "")
        body_xml = _html.escape(body_text or "")
        to_xml = _html.escape(to_email.strip())
        soap = f"""<?xml version="1.0" encoding="utf-8"?>
<soap:Envelope xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
               xmlns:m="http://schemas.microsoft.com/exchange/services/2006/messages"
               xmlns:t="http://schemas.microsoft.com/exchange/services/2006/types"
               xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Header>
    <t:RequestServerVersion Version="Exchange2016" />
  </soap:Header>
  <soap:Body>
    <m:CreateItem MessageDisposition="SendAndSaveCopy">
      <m:SavedItemFolderId><t:DistinguishedFolderId Id="sentitems" /></m:SavedItemFolderId>
      <m:Items>
        <t:Message>
          <t:ItemClass>IPM.Note</t:ItemClass>
          <t:Subject>{subj_xml}</t:Subject>
          <t:Body BodyType="Text">{body_xml}</t:Body>
          <t:ToRecipients><t:Mailbox><t:EmailAddress>{to_xml}</t:EmailAddress></t:Mailbox></t:ToRecipients>
        </t:Message>
      </m:Items>
    </m:CreateItem>
  </soap:Body>
</soap:Envelope>"""
        resp = hcl.post(M365_EWS_ENDPOINT, content=soap.encode("utf-8"), headers=headers, auth=basic_auth)
        if resp.status_code == 200 and ("ResponseClass=\"Success\"" in resp.text or "NoError" in resp.text):
            return {"ok": True, "transport": "M365_EWS_443", "message_id": f"<ews-{int(time.time() * 1000)}@outlook.office365.com>", "detail": "Dispatched via Microsoft 365 EWS HTTPS (Port 443)"}
        if resp.status_code in (401, 403):
            return {"ok": False, "transport": "M365_EWS_443", "error_category": "BASIC_AUTH_DISABLED", "detail": "EWS rejected Basic Auth (401/403)."}
        return {"ok": False, "transport": "M365_EWS_443", "error_category": "M365_ERROR", "detail": f"EWS HTTP {resp.status_code}: {resp.text[:220]}"}
    except Exception as exc:
        cat, msg = classify_entra_error(f"{type(exc).__name__}: {str(exc)}")
        return {"ok": False, "transport": "M365_EWS_443", "error_category": cat, "detail": msg}
    finally:
        if own:
            hcl.close()


def _ews_fetch_replies(mb: Dict[str, Any], since_days: int = 7, limit: int = 50, client: Optional[httpx.Client] = None) -> Dict[str, Any]:
    own = client is None
    hcl = client or httpx.Client(timeout=15.0, follow_redirects=True)
    try:
        headers, basic_auth = _ews_headers_and_auth(mb)
        if not basic_auth:
            return {"ok": False, "transport": "M365_EWS_443", "messages": [], "error_category": "AUTH_FAILED", "detail": "Missing Microsoft 365 credentials."}

        find_soap = f"""<?xml version="1.0" encoding="utf-8"?>
<soap:Envelope xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
               xmlns:m="http://schemas.microsoft.com/exchange/services/2006/messages"
               xmlns:t="http://schemas.microsoft.com/exchange/services/2006/types"
               xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Header><t:RequestServerVersion Version="Exchange2016" /></soap:Header>
  <soap:Body>
    <m:FindItem Traversal="Shallow">
      <m:ItemShape><t:BaseShape>IdOnly</t:BaseShape></m:ItemShape>
      <m:IndexedPageItemView MaxEntriesReturned="{min(limit, 50)}" Offset="0" BasePoint="Beginning" />
      <m:SortOrder><t:FieldOrder Order="Descending"><t:FieldURI FieldURI="item:DateTimeReceived" /></t:FieldOrder></m:SortOrder>
      <m:ParentFolderIds><t:DistinguishedFolderId Id="inbox" /></m:ParentFolderIds>
    </m:FindItem>
  </soap:Body>
</soap:Envelope>"""
        f_resp = hcl.post(M365_EWS_ENDPOINT, content=find_soap.encode("utf-8"), headers=headers, auth=basic_auth)
        if f_resp.status_code in (401, 403):
            return {"ok": False, "transport": "M365_EWS_443", "messages": [], "error_category": "BASIC_AUTH_DISABLED", "detail": "EWS Basic Auth rejected (401/403)."}
        if f_resp.status_code != 200:
            return {"ok": False, "transport": "M365_EWS_443", "messages": [], "error_category": "M365_ERROR", "detail": f"EWS FindItem HTTP {f_resp.status_code}"}

        root = ET.fromstring(f_resp.text)
        item_ids: List[str] = []
        for elem in root.iter():
            if elem.tag.endswith("ItemId") and elem.attrib.get("Id"):
                item_ids.append(elem.attrib["Id"])
        if not item_ids:
            return {"ok": True, "transport": "M365_EWS_443", "messages": [], "detail": "Connected via EWS HTTPS 443 (0 recent items)"}

        ids_xml = "".join(f'<t:ItemId Id="{_html.escape(iid)}" />' for iid in item_ids[:limit])
        get_soap = f"""<?xml version="1.0" encoding="utf-8"?>
<soap:Envelope xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
               xmlns:m="http://schemas.microsoft.com/exchange/services/2006/messages"
               xmlns:t="http://schemas.microsoft.com/exchange/services/2006/types"
               xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
  <soap:Header><t:RequestServerVersion Version="Exchange2016" /></soap:Header>
  <soap:Body>
    <m:GetItem>
      <m:ItemShape>
        <t:BaseShape>Default</t:BaseShape>
        <t:BodyType>Text</t:BodyType>
      </m:ItemShape>
      <m:ItemIds>{ids_xml}</m:ItemIds>
    </m:GetItem>
  </soap:Body>
</soap:Envelope>"""
        g_resp = hcl.post(M365_EWS_ENDPOINT, content=get_soap.encode("utf-8"), headers=headers, auth=basic_auth)
        if g_resp.status_code != 200:
            return {"ok": True, "transport": "M365_EWS_443", "messages": [], "detail": f"EWS GetItem HTTP {g_resp.status_code}"}

        g_root = ET.fromstring(g_resp.text)
        messages: List[Dict[str, Any]] = []
        cutoff = datetime.now(timezone.utc) - timedelta(days=since_days)
        for msg_el in g_root.iter():
            if not msg_el.tag.endswith("Message"):
                continue
            subj = ""
            body = ""
            sender_em = ""
            msg_id = ""
            in_reply_to = ""
            dt_recv = ""
            for ch in msg_el:
                local = ch.tag.split("}")[-1]
                if local == "Subject":
                    subj = (ch.text or "").strip()
                elif local == "Body":
                    body = (ch.text or "").strip()
                elif local == "InternetMessageId":
                    msg_id = (ch.text or "").strip()
                elif local == "InReplyTo":
                    in_reply_to = (ch.text or "").strip()
                elif local == "DateTimeReceived":
                    dt_recv = (ch.text or "").strip()
                elif local in ("From", "Sender"):
                    for sub in ch.iter():
                        if sub.tag.split("}")[-1] == "EmailAddress" and sub.text:
                            sender_em = sub.text.strip().lower()
            recv_dt = _parse_iso_expiry(dt_recv)
            if recv_dt and recv_dt < cutoff:
                continue
            if sender_em:
                messages.append({
                    "sender_email": sender_em,
                    "subject": subj or "Re: Inquiry",
                    "body": body,
                    "message_id": msg_id,
                    "in_reply_to": in_reply_to,
                    "references": in_reply_to,
                    "received_at": dt_recv,
                })
        return {"ok": True, "transport": "M365_EWS_443", "messages": messages, "detail": f"Fetched {len(messages)} messages via EWS HTTPS 443"}
    except Exception as exc:
        cat, msg = classify_entra_error(f"{type(exc).__name__}: {str(exc)}")
        return {"ok": False, "transport": "M365_EWS_443", "messages": [], "error_category": cat, "detail": msg}
    finally:
        if own:
            hcl.close()


def test_m365_https_connection(mb: Dict[str, Any]) -> Dict[str, Any]:
    """Tests Microsoft 365 connectivity purely over HTTPS Port 443 (Graph API -> EWS fallback)."""
    mb_id = mb.get("id") or mb.get("mailbox_id")
    email_addr = (mb.get("email_address") or "").strip().lower()
    with httpx.Client(timeout=12.0, follow_redirects=True) as hcl:
        tok_res = acquire_m365_token(mb, client=hcl)
        if tok_res.get("ok"):
            acc = tok_res["access_token"]
            auth_mode = tok_res.get("auth_mode", "GRAPH_OAUTH")
            _persist_mailbox_updates(mb_id, tok_res.get("token_updates", {}))
            if auth_mode == "GRAPH_APP_ONLY" and email_addr:
                url = f"{M365_GRAPH_BASE}/users/{urllib.parse.quote(email_addr)}/mailFolders/Inbox"
            else:
                url = f"{M365_GRAPH_BASE}/me/mailFolders/Inbox"
            r = hcl.get(url, headers={"Authorization": f"Bearer {acc}"})
            if r.status_code == 200:
                return {
                    "ok": True,
                    "host": "graph.microsoft.com",
                    "port": 443,
                    "transport": "M365_GRAPH_443",
                    "auth_mode": auth_mode,
                    "detail": f"Authenticated graph.microsoft.com:443 ({auth_mode})",
                }
            # Fallback check: user profile (/me) or app-only permission error details
            return {
                "ok": False,
                "host": "graph.microsoft.com",
                "port": 443,
                "transport": "M365_GRAPH_443",
                "error_category": "GRAPH_PERMISSION_DENIED" if r.status_code in (401, 403) else "M365_ERROR",
                "detail": f"Graph API HTTP {r.status_code}: {r.text[:220]}",
            }

        # Fallback: Exchange Web Services over HTTPS Port 443
        ews_res = _ews_test_connection(mb, client=hcl)
        if ews_res.get("ok"):
            return {
                "ok": True,
                "host": "outlook.office365.com",
                "port": 443,
                "transport": "M365_EWS_443",
                "auth_mode": "EWS_HTTPS",
                "detail": ews_res["detail"],
            }

        # Pick the sharpest diagnostic reason
        detail = tok_res.get("detail") or ews_res.get("detail") or "Microsoft 365 HTTPS 443 authentication failed."
        err_cat = tok_res.get("error_category") or ews_res.get("error_category") or "M365_ERROR"
        if tok_res.get("error_category") in ("MFA_REQUIRED", "AUTH_FAILED", "TENANT_POLICY_BLOCKED"):
            detail = tok_res["detail"]
            err_cat = tok_res["error_category"]
        return {
            "ok": False,
            "host": "graph.microsoft.com",
            "port": 443,
            "transport": "M365_GRAPH_443",
            "error_category": err_cat,
            "detail": detail,
        }


def send_m365_https_mail(
    mb: Dict[str, Any],
    to_email: str,
    subject: str,
    body_text: str,
    reply_to: str = "",
    in_reply_to: str = "",
    body_html: str = "",
) -> Dict[str, Any]:
    """
    Sends email via Microsoft 365 over HTTPS Port 443 (Graph sendMail -> EWS fallback).
    Never uses SMTP port 587 or external webhook URLs.
    """
    from email.utils import make_msgid as _m365_msgid
    mb_id = mb.get("id") or mb.get("mailbox_id")
    from_email = (mb.get("email_address") or "").strip().lower()
    if not to_email or "@" not in to_email:
        return {"ok": False, "transport": "M365_GRAPH_443", "error_category": "INVALID_RECIPIENT", "detail": "Invalid recipient email."}

    with httpx.Client(timeout=15.0, follow_redirects=True) as hcl:
        tok_res = acquire_m365_token(mb, client=hcl)
        if tok_res.get("ok"):
            acc = tok_res["access_token"]
            auth_mode = tok_res.get("auth_mode", "GRAPH_OAUTH")
            _persist_mailbox_updates(mb_id, tok_res.get("token_updates", {}))

            endpoint = (
                f"{M365_GRAPH_BASE}/users/{urllib.parse.quote(from_email)}/sendMail"
                if (auth_mode == "GRAPH_APP_ONLY" and from_email)
                else f"{M365_GRAPH_BASE}/me/sendMail"
            )
            use_html = bool((body_html or "").strip())
            msg_obj: Dict[str, Any] = {
                "subject": subject or "",
                "body": {
                    "contentType": "HTML" if use_html else "Text",
                    "content": body_html if use_html else (body_text or ""),
                },
                "toRecipients": [{"emailAddress": {"address": to_email.strip()}}],
            }
            eff_reply_to = (reply_to or from_email).strip()
            if eff_reply_to:
                msg_obj["replyTo"] = [{"emailAddress": {"address": eff_reply_to}}]
            if in_reply_to:
                msg_obj["internetMessageHeaders"] = [
                    {"name": "In-Reply-To", "value": in_reply_to.strip()},
                    {"name": "References", "value": in_reply_to.strip()},
                ]
            resp = hcl.post(
                endpoint,
                headers={"Authorization": f"Bearer {acc}", "Content-Type": "application/json"},
                json={"message": msg_obj, "saveToSentItems": True},
            )
            if resp.status_code in (200, 202, 204):
                dom = from_email.split("@")[-1] if "@" in from_email else "outlook.com"
                return {
                    "ok": True,
                    "transport": "M365_GRAPH_443",
                    "auth_mode": auth_mode,
                    "message_id": _m365_msgid(domain=dom),
                    "detail": f"Dispatched via Microsoft Graph API HTTPS 443 ({auth_mode})",
                }
            # If 401 cached token expired mid-flight, clear token cache once
            if resp.status_code == 401 and mb.get("oauth_refresh_token"):
                _persist_mailbox_updates(mb_id, {"oauth_access_token": "", "oauth_expires_at": ""})
            return {
                "ok": False,
                "transport": "M365_GRAPH_443",
                "error_category": "GRAPH_SEND_FAILED",
                "detail": f"Microsoft Graph sendMail HTTP {resp.status_code}: {resp.text[:240]}",
            }

        # Fallback: EWS over HTTPS Port 443
        ews_send = _ews_send_mail(mb, to_email=to_email, subject=subject, body_text=body_text, reply_to=reply_to, client=hcl)
        if ews_send.get("ok"):
            return ews_send

        return {
            "ok": False,
            "transport": "M365_GRAPH_443",
            "error_category": tok_res.get("error_category") or ews_send.get("error_category") or "M365_ERROR",
            "detail": tok_res.get("detail") or ews_send.get("detail") or "Microsoft 365 HTTPS 443 send failed.",
        }


def fetch_m365_https_replies(mb: Dict[str, Any], since_days: int = 7, limit: int = 50) -> Dict[str, Any]:
    """
    Fetches recent Inbox replies from Microsoft 365 purely over HTTPS Port 443
    (Microsoft Graph Mail.Read -> EWS HTTPS fallback).
    Returns {ok, transport, messages: [{sender_email, subject, body, message_id, in_reply_to, references, received_at}], detail}.
    """
    mb_id = mb.get("id") or mb.get("mailbox_id")
    from_email = (mb.get("email_address") or "").strip().lower()
    cutoff_iso = (datetime.now(timezone.utc) - timedelta(days=since_days)).strftime("%Y-%m-%dT%H:%M:%SZ")

    with httpx.Client(timeout=15.0, follow_redirects=True) as hcl:
        tok_res = acquire_m365_token(mb, client=hcl)
        if tok_res.get("ok"):
            acc = tok_res["access_token"]
            auth_mode = tok_res.get("auth_mode", "GRAPH_OAUTH")
            _persist_mailbox_updates(mb_id, tok_res.get("token_updates", {}))

            base_user = (
                f"{M365_GRAPH_BASE}/users/{urllib.parse.quote(from_email)}"
                if (auth_mode == "GRAPH_APP_ONLY" and from_email)
                else f"{M365_GRAPH_BASE}/me"
            )
            params = {
                "$top": str(min(limit, 50)),
                "$select": "subject,body,bodyPreview,from,sender,internetMessageId,receivedDateTime,conversationId",
                "$orderby": "receivedDateTime desc",
                "$filter": f"receivedDateTime ge {cutoff_iso}",
            }
            resp = hcl.get(f"{base_user}/mailFolders/Inbox/messages", headers={"Authorization": f"Bearer {acc}"}, params=params)
            if resp.status_code == 200:
                raw_vals = resp.json().get("value") or []
                msgs: List[Dict[str, Any]] = []
                for item in raw_vals:
                    sender_obj = ((item.get("from") or {}).get("emailAddress") or (item.get("sender") or {}).get("emailAddress") or {})
                    sender_em = (sender_obj.get("address") or "").strip().lower()
                    if not sender_em:
                        continue
                    body_obj = item.get("body") or {}
                    raw_body = body_obj.get("content") or item.get("bodyPreview") or ""
                    if str(body_obj.get("contentType") or "").lower() == "html":
                        raw_body = _strip_html_to_text(raw_body)
                    msgs.append({
                        "sender_email": sender_em,
                        "subject": (item.get("subject") or "Re: Inquiry").strip(),
                        "body": raw_body.strip(),
                        "message_id": (item.get("internetMessageId") or item.get("id") or "").strip(),
                        "in_reply_to": "",
                        "references": "",
                        "received_at": item.get("receivedDateTime") or "",
                    })
                return {
                    "ok": True,
                    "transport": "M365_GRAPH_443",
                    "messages": msgs,
                    "detail": f"Synced {len(msgs)} inbox messages via Microsoft Graph HTTPS 443",
                }
            return {
                "ok": False,
                "transport": "M365_GRAPH_443",
                "messages": [],
                "error_category": "GRAPH_READ_FAILED",
                "detail": f"Microsoft Graph messages HTTP {resp.status_code}: {resp.text[:220]}",
            }

        ews_res = _ews_fetch_replies(mb, since_days=since_days, limit=limit, client=hcl)
        if ews_res.get("ok"):
            return ews_res

        return {
            "ok": False,
            "transport": "M365_GRAPH_443",
            "messages": [],
            "error_category": tok_res.get("error_category") or ews_res.get("error_category") or "M365_ERROR",
            "detail": tok_res.get("detail") or ews_res.get("detail") or "Microsoft 365 HTTPS 443 reply sync failed.",
        }


def build_m365_oauth_authorize_url(
    redirect_uri: str,
    state: str,
    login_hint: str = "",
    tenant_id: str = "",
    client_id: str = "",
) -> str:
    """Builds the Microsoft Identity v2.0 interactive OAuth2 authorize URL (HTTPS 443)."""
    eff_client = (client_id or "").strip() or os.getenv("M365_CLIENT_ID", "").strip() or M365_PUBLIC_CLIENT_ID
    if not eff_client:
        return ""
    eff_tenant = (tenant_id or "").strip() or resolve_m365_tenant(None, login_hint)
    q = {
        "client_id": eff_client,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "response_mode": "query",
        "scope": M365_GRAPH_SCOPE,
        "state": state,
        "prompt": "select_account",
    }
    if login_hint:
        q["login_hint"] = login_hint.strip()
    return f"{M365_LOGIN_BASE}/{urllib.parse.quote(eff_tenant)}/oauth2/v2.0/authorize?{urllib.parse.urlencode(q)}"


def exchange_m365_oauth_code(
    code: str,
    redirect_uri: str,
    tenant_id: str = "",
    client_id: str = "",
    client_secret: str = "",
) -> Dict[str, Any]:
    """Exchanges an interactive Microsoft Identity OAuth2 authorization code for access + refresh tokens."""
    eff_client = (client_id or "").strip() or os.getenv("M365_CLIENT_ID", "").strip() or M365_PUBLIC_CLIENT_ID
    eff_secret = (client_secret or "").strip() or os.getenv("M365_CLIENT_SECRET", "").strip()
    if not eff_client:
        return {"ok": False, "error_category": "OAUTH_APP_CONFIG", "detail": "Server M365_CLIENT_ID environment variable is not configured."}
    eff_tenant = (tenant_id or "").strip() or os.getenv("M365_TENANT_ID", "").strip() or "common"
    data: Dict[str, str] = {
        "client_id": eff_client,
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "scope": M365_GRAPH_SCOPE,
    }
    if eff_secret:
        data["client_secret"] = eff_secret
    try:
        with httpx.Client(timeout=15.0, follow_redirects=True) as hcl:
            resp = hcl.post(f"{M365_LOGIN_BASE}/{urllib.parse.quote(eff_tenant)}/oauth2/v2.0/token", data=data)
            if resp.status_code == 200:
                payload = resp.json()
                now = datetime.now(timezone.utc)
                return {
                    "ok": True,
                    "oauth_access_token": payload.get("access_token", ""),
                    "oauth_refresh_token": payload.get("refresh_token", ""),
                    "oauth_expires_at": (now + timedelta(seconds=int(payload.get("expires_in", 3600)))).isoformat(),
                    "m365_auth_mode": "GRAPH_OAUTH",
                }
            cat, msg = classify_entra_error(resp.text[:400])
            return {"ok": False, "error_category": cat, "detail": msg}
    except Exception as exc:
        cat, msg = classify_entra_error(f"{type(exc).__name__}: {str(exc)}")
        return {"ok": False, "error_category": cat, "detail": msg}


def start_m365_device_code(mb: Dict[str, Any], tenant_id: str = "", client_id: str = "") -> Dict[str, Any]:
    """
    Starts Microsoft OAuth 2.0 Device Code authorization over HTTPS Port 443.
    Does not require a custom Redirect URI registration for the host domain.
    """
    email_addr = (mb.get("email_address") or "").strip().lower()
    eff_tenant = (tenant_id or "").strip() or resolve_m365_tenant(mb, email_addr)
    eff_client = (
        (client_id or "").strip()
        or (mb.get("oauth_client_id") or "").strip()
        or (mb.get("m365_client_id") or "").strip()
        or os.getenv("M365_CLIENT_ID", "").strip()
        or M365_PUBLIC_CLIENT_ID
    )
    if not eff_client:
        return {
            "ok": False,
            "error_category": "OAUTH_APP_CONFIG",
            "detail": "Server M365_CLIENT_ID is not set in environment variables; using Email + Password (EWS HTTPS 443 / Outlook SMTP & IMAP / Relay).",
        }
    try:
        with httpx.Client(timeout=15.0, follow_redirects=True) as hcl:
            resp = hcl.post(
                f"{M365_LOGIN_BASE}/{urllib.parse.quote(eff_tenant)}/oauth2/v2.0/devicecode",
                data={"client_id": eff_client, "scope": M365_GRAPH_SCOPE},
            )
            payload = resp.json() if "json" in resp.headers.get("content-type", "") else {}
            if resp.status_code == 200 and payload.get("device_code") and payload.get("user_code"):
                return {
                    "ok": True,
                    "device_code": payload["device_code"],
                    "user_code": payload["user_code"],
                    "verification_uri": payload.get("verification_uri") or "https://microsoft.com/devicelogin",
                    "expires_in": int(payload.get("expires_in") or 900),
                    "interval": int(payload.get("interval") or 5),
                    "message": payload.get("message") or "",
                    "tenant_id": eff_tenant,
                    "client_id": eff_client,
                }
            err_txt = payload.get("error_description") or resp.text[:400]
            cat, msg = classify_entra_error(err_txt)
            return {"ok": False, "error_category": cat, "detail": msg}
    except Exception as exc:
        cat, msg = classify_entra_error(f"{type(exc).__name__}: {str(exc)}")
        return {"ok": False, "error_category": cat, "detail": msg}


def poll_m365_device_code(
    device_code: str,
    mb: Optional[Dict[str, Any]] = None,
    tenant_id: str = "",
    client_id: str = "",
    client_secret: str = "",
) -> Dict[str, Any]:
    """Polls Microsoft Identity v2.0 token endpoint once for a Device Code flow."""
    mb_d = mb if isinstance(mb, dict) else {}
    eff_tenant = (tenant_id or "").strip() or resolve_m365_tenant(mb_d, mb_d.get("email_address") or "")
    eff_client = (
        (client_id or "").strip()
        or (mb_d.get("oauth_client_id") or "").strip()
        or os.getenv("M365_CLIENT_ID", "").strip()
        or M365_PUBLIC_CLIENT_ID
    )
    eff_secret = (
        (client_secret or "").strip()
        or (mb_d.get("oauth_client_secret") or "").strip()
        or os.getenv("M365_CLIENT_SECRET", "").strip()
    )
    data: Dict[str, str] = {
        "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
        "client_id": eff_client,
        "device_code": device_code,
    }
    if eff_secret:
        data["client_secret"] = eff_secret
    try:
        with httpx.Client(timeout=15.0, follow_redirects=True) as hcl:
            resp = hcl.post(f"{M365_LOGIN_BASE}/{urllib.parse.quote(eff_tenant)}/oauth2/v2.0/token", data=data)
            payload = resp.json() if "json" in resp.headers.get("content-type", "") else {}
            if resp.status_code == 200 and payload.get("access_token"):
                now = datetime.now(timezone.utc)
                return {
                    "ok": True,
                    "status": "CONNECTED",
                    "oauth_access_token": payload["access_token"],
                    "oauth_refresh_token": payload.get("refresh_token", ""),
                    "oauth_expires_at": (now + timedelta(seconds=int(payload.get("expires_in", 3600)))).isoformat(),
                    "oauth_tenant_id": eff_tenant,
                    "oauth_client_id": eff_client,
                    "m365_auth_mode": "GRAPH_OAUTH",
                }
            err_code = str(payload.get("error") or "").strip().lower()
            if err_code in ("authorization_pending", "slow_down"):
                return {
                    "ok": False,
                    "status": "PENDING",
                    "detail": "Waiting for Microsoft sign-in confirmation...",
                }
            if err_code == "expired_token":
                return {"ok": False, "status": "EXPIRED", "detail": "Device code expired. Generate a new code and try again."}
            if err_code in ("authorization_declined", "access_denied"):
                return {"ok": False, "status": "DENIED", "detail": "Microsoft authorization was cancelled or denied."}
            cat, msg = classify_entra_error(payload.get("error_description") or resp.text[:400])
            return {"ok": False, "status": "ERROR", "error_category": cat, "detail": msg}
    except Exception as exc:
        cat, msg = classify_entra_error(f"{type(exc).__name__}: {str(exc)}")
        return {"ok": False, "status": "ERROR", "error_category": cat, "detail": msg}
