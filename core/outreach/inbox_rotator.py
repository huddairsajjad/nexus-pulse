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


def detect_mailbox_provider(
    email_address: str,
    explicit_provider: Optional[str] = None,
    smtp_host: str = "",
    webhook_url: str = "",
) -> str:
    """Normalizes provider to 'google', 'microsoft365', or 'custom_smtp' without cross-contaminating providers."""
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
    wh = (webhook_url or "").strip().lower()
    if dom in ("outlook.com", "hotmail.com", "live.com", "msn.com") or dom.startswith("outlook.") or "office365" in sh or "outlook." in sh or "graph.microsoft.com" in sh or "logic.azure.com" in wh:
        return "microsoft365"
    if dom in ("gmail.com", "googlemail.com") or "gmail.com" in sh or "script.google.com" in wh:
        return "google"
    if "hook." in wh and "make.com" in wh:
        return "custom_smtp"
    return "custom_smtp"


def validate_mailbox_provider_email_isolation(
    email_address: str,
    provider: str,
    smtp_host: str = "",
    imap_host: str = "",
    webhook_url: str = "",
) -> None:
    """
    Strictly blocks cross-provider email/host/webhook contamination:
    - Google / Gmail mailboxes cannot use Microsoft (@outlook/@hotmail/@live/@msn), Yahoo, Zoho, or M365 endpoints.
    - Microsoft 365 & Custom SMTP mailboxes cannot use @gmail.com/@googlemail.com, Gmail SMTP/IMAP, or Google Apps Script URLs.
    """
    prov = (provider or "").strip().lower()
    if prov == "gmail":
        prov = "google"
    em = (email_address or "").strip().lower()
    dom = em.split("@")[-1] if "@" in em else ""
    sh = (smtp_host or "").strip().lower()
    ih = (imap_host or "").strip().lower()
    wh = (webhook_url or "").strip().lower()

    m365_consumer_doms = ("outlook.com", "hotmail.com", "live.com", "msn.com")
    other_non_google_doms = ("yahoo.com", "ymail.com", "aol.com", "icloud.com", "me.com", "zoho.com", "proton.me", "protonmail.com")
    if prov == "google":
        if dom in m365_consumer_doms or dom.startswith("outlook.") or dom in other_non_google_doms:
            raise ValueError(
                f"Provider mismatch: '{em}' is not a Google/Gmail address. Enroll it under Microsoft 365 or Custom SMTP."
            )
        if any(tok in sh or tok in ih for tok in ("office365", "outlook.", "graph.microsoft.com")) or "logic.azure.com" in wh:
            raise ValueError(
                "Provider mismatch: Microsoft 365 servers/webhooks cannot be stored inside the Google / Gmail tab."
            )
    elif prov == "microsoft365":
        if dom in ("gmail.com", "googlemail.com"):
            raise ValueError(
                f"Provider mismatch: '{em}' is a Gmail address. Configure it under the Google / Gmail tab."
            )
        if "gmail.com" in sh or "gmail.com" in ih or "script.google.com" in wh:
            raise ValueError(
                "Provider mismatch: Gmail hosts/Apps Script URLs cannot be stored inside the Microsoft 365 tab."
            )
    elif prov == "custom_smtp":
        if dom in ("gmail.com", "googlemail.com"):
            raise ValueError(
                f"Provider mismatch: '{em}' is a Gmail address. Configure it under the Google / Gmail tab."
            )
        if "gmail.com" in sh or "gmail.com" in ih or "script.google.com" in wh:
            raise ValueError(
                "Provider mismatch: Gmail hosts/Apps Script URLs cannot be stored inside Custom SMTP."
            )


def _safe_mx_hints(domain: str) -> Dict[str, Any]:
    """Resolves DNS MX provider hints quickly while skipping synthetic test domains."""
    dom = (domain or "").strip().lower()
    if not dom or dom.endswith((".test", ".example", ".local", ".invalid", "-test.io", "webhook-test.io", "outreach-test.io")):
        return {}
    if (os.getenv("PYTEST_CURRENT_TEST") or os.getenv("NEXUS_TEST_MODE")) and not os.getenv("NEXUS_ENABLE_LIVE_DNS_IN_TESTS"):
        return {}
    try:
        from .mx_verifier import resolve_mx_provider_hints
        return resolve_mx_provider_hints(dom, timeout=2.0) or {}
    except Exception:
        return {}


def resolve_provider_defaults(
    email_address: str,
    provider: Optional[str] = None,
    smtp_host: str = "",
    smtp_port: Optional[int] = None,
    imap_host: str = "",
    imap_port: Optional[int] = None,
    webhook_url: str = "",
) -> Dict[str, Any]:
    """Resolves smart SMTP/IMAP defaults via provider + MX inspection for Google, M365, and Custom SMTP."""
    email = (email_address or "").strip().lower()
    dom = email.split("@")[-1] if "@" in email else ""
    prov = detect_mailbox_provider(email, provider, smtp_host, webhook_url=webhook_url)

    sh = (smtp_host or "").strip()
    ih = (imap_host or "").strip()
    sp = int(smtp_port or 0)
    ip = int(imap_port or 0)
    mx_hint: Dict[str, Any] = {}

    if dom and (prov == "custom_smtp" or not sh or not ih):
        mx_hint = _safe_mx_hints(dom)
        if not (provider or "").strip() and mx_hint.get("provider_hint") in ("microsoft365", "google"):
            prov = mx_hint["provider_hint"]

    if prov == "google":
        sh = sh or "smtp.gmail.com"
        sp = sp or 587
        ih = ih or "imap.gmail.com"
        ip = ip or 993
    elif prov == "microsoft365":
        sh = sh or "graph.microsoft.com"
        sp = sp or 443
        ih = ih or "graph.microsoft.com"
        ip = ip or 443
    else:
        sh = sh or mx_hint.get("smtp_host") or (f"mail.{dom}" if dom else "")
        sp = sp or int(mx_hint.get("smtp_port") or 465)
        ih = ih or mx_hint.get("imap_host") or (f"mail.{dom}" if dom else "")
        ip = ip or int(mx_hint.get("imap_port") or 993)

    return {
        "provider": prov,
        "provider_hint": mx_hint.get("provider_hint", prov),
        "mx_host": mx_hint.get("mx_host", ""),
        "smtp_host": sh,
        "smtp_port": sp,
        "imap_host": ih,
        "imap_port": ip,
    }


def classify_mail_error(exc: Exception, host: str = "", port: int = 0) -> tuple:
    """
    Distinguishes outbound firewall/port blocking from credential rejection or TLS handshake failures.
    Returns (error_category, human_readable_detail).
    """
    raw = str(exc or "").strip()
    low = f"{type(exc).__name__} {raw}".lower()
    hp = f"{host}:{port}" if (host and port) else (host or "mail server")

    auth_tokens = (
        "smtpauthenticationerror",
        "authenticationfailed",
        "authentication unsuccessful",
        "basic authentication is disabled",
        "535 ",
        "534 ",
        "5.7.8",
        "5.7.139",
        "invalid credentials",
        "incorrect authentication data",
        "login failed",
        "username and password not accepted",
        "accountnotfound",
    )
    if any(t in low for t in auth_tokens):
        return (
            "AUTH_FAILED",
            f"Connected to {hp}, but credentials were rejected ({type(exc).__name__}: {raw or 'Authentication failed'}).",
        )

    net_tokens = (
        "timeouterror",
        "timed out",
        "connectionrefusederror",
        "connection refused",
        "network is unreachable",
        "no route to host",
        "name or service not known",
        "getaddrinfo failed",
        "winerror 10060",
        "winerror 10061",
        "errno 110",
        "errno 111",
        "errno 113",
        "smtpconnecterror",
        "smtpserverdisconnected",
    )
    if any(t in low for t in net_tokens) or isinstance(exc, (TimeoutError, ConnectionRefusedError, OSError)):
        return (
            "PORT_BLOCKED",
            f"Outbound mail port {port or 'SMTP/IMAP'} on {host or 'server'} is blocked or unreachable ({type(exc).__name__}: {raw}).",
        )

    if any(t in low for t in ("ssl", "tls", "certificate", "wrong version number", "starttls")):
        return (
            "TLS_ERROR",
            f"TLS/SSL negotiation failed on {hp} ({type(exc).__name__}: {raw}).",
        )

    return ("MAIL_ERROR", f"{type(exc).__name__}: {raw}")


def prioritize_reachable_endpoints(
    candidates: List[tuple],
    timeout: float = 1.6,
    max_probe: int = 8,
) -> List[tuple]:
    """
    Reorders (host, port, security) candidates by live TCP reachability in parallel (<2s)
    so open Custom SMTP/IMAP ports run first and firewalled ports do not exhaust serial budgets.
    Skipped in test environments so mocked smtplib/imaplib unit tests stay deterministic.
    """
    if not candidates or len(candidates) <= 1:
        return list(candidates)
    if os.getenv("PYTEST_CURRENT_TEST") or os.getenv("NEXUS_TEST_MODE") or os.getenv("TESTING"):
        return list(candidates)

    import socket
    from concurrent.futures import ThreadPoolExecutor

    subset = list(candidates[:max_probe])
    tail = list(candidates[max_probe:])
    unique_pairs = list(dict.fromkeys((str(h), int(p)) for h, p, _ in subset))

    def _probe(hp: tuple) -> tuple:
        host, port = hp
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return (hp, True)
        except Exception:
            return (hp, False)

    reach_map: Dict[tuple, bool] = {}
    try:
        with ThreadPoolExecutor(max_workers=min(8, len(unique_pairs))) as pool:
            for hp, ok in pool.map(_probe, unique_pairs):
                reach_map[hp] = ok
    except Exception:
        return list(candidates)

    reachable = [c for c in subset if reach_map.get((str(c[0]), int(c[1])))]
    unreachable = [c for c in subset if not reach_map.get((str(c[0]), int(c[1])))]
    # If at least one endpoint is reachable, try reachable ones first (and keep 1 fallback)
    if reachable:
        return reachable + unreachable[:1] + tail
    return subset + tail


def build_smtp_transport_candidates(
    email_address: str,
    provider: Optional[str] = None,
    primary_host: str = "",
    primary_port: int = 587,
    primary_security: str = "",
) -> List[tuple]:
    """
    Builds ordered unique (host, port, security) SMTP candidates where security is 'ssl', 'starttls', or 'plain'.
    Custom SMTP automatically probes 465 (SSL), 587 (STARTTLS), 2525 (STARTTLS), and 25 (STARTTLS/plain).
    """
    email = (email_address or "").strip().lower()
    dom = email.split("@")[-1] if "@" in email else ""
    prov = detect_mailbox_provider(email, provider, primary_host)
    candidates: List[tuple] = []

    def _add(h: str, p: int, sec: str):
        h_c = (h or "").strip()
        sec_c = (sec or "").strip().lower() or ("ssl" if int(p) == 465 else "starttls")
        item = (h_c, int(p), sec_c)
        if h_c and item not in candidates:
            candidates.append(item)

    if prov == "google":
        _add("smtp.gmail.com", 587, "starttls")
        _add("smtp.gmail.com", 465, "ssl")
        return candidates[:4]

    if prov == "microsoft365":
        if dom in ("outlook.com", "hotmail.com", "live.com", "msn.com"):
            _add("smtp-mail.outlook.com", 587, "starttls")
            _add("smtp.office365.com", 587, "starttls")
        else:
            _add("smtp.office365.com", 587, "starttls")
            _add("smtp-mail.outlook.com", 587, "starttls")
        _add("smtp.office365.com", 465, "ssl")
        return candidates[:4]

    if primary_host and primary_host.lower() not in ("graph.microsoft.com",):
        pp = int(primary_port or 587)
        if primary_security:
            _add(primary_host, pp, primary_security)
        if pp == 465:
            _add(primary_host, 465, "ssl")
            _add(primary_host, 587, "starttls")
            _add(primary_host, 2525, "starttls")
        else:
            _add(primary_host, pp, "starttls")
            _add(primary_host, 465, "ssl")
            _add(primary_host, 2525, "starttls")

    mx_hint = _safe_mx_hints(dom) if dom else {}
    if mx_hint.get("provider_hint") == "microsoft365":
        _add("smtp-mail.outlook.com", 587, "starttls")
        _add("smtp.office365.com", 587, "starttls")
    elif mx_hint.get("provider_hint") == "google":
        _add("smtp.gmail.com", 587, "starttls")
        _add("smtp.gmail.com", 465, "ssl")
    elif mx_hint.get("smtp_host"):
        mh = mx_hint["smtp_host"]
        mp = int(mx_hint.get("smtp_port") or 465)
        if mp == 465:
            _add(mh, 465, "ssl")
            _add(mh, 587, "starttls")
            _add(mh, 2525, "starttls")
        else:
            _add(mh, mp, "starttls")
            _add(mh, 465, "ssl")
            _add(mh, 2525, "starttls")

    if dom:
        for host_c in (f"mail.{dom}", f"smtp.{dom}"):
            _add(host_c, 465, "ssl")
            _add(host_c, 587, "starttls")
            _add(host_c, 2525, "starttls")
            _add(host_c, 25, "starttls")
    return candidates[:8]


def build_smtp_candidates(email_address: str, provider: Optional[str] = None, primary_host: str = "", primary_port: int = 587) -> List[tuple]:
    """Builds ordered unique (host, port) SMTP fallback candidates with MX prioritization."""
    seen: List[tuple] = []
    for h, p, _ in build_smtp_transport_candidates(email_address, provider=provider, primary_host=primary_host, primary_port=primary_port):
        if (h, p) not in seen:
            seen.append((h, p))
    return seen[:10]


def build_imap_transport_candidates(
    email_address: str,
    provider: Optional[str] = None,
    primary_host: str = "",
    primary_port: int = 993,
    primary_security: str = "",
) -> List[tuple]:
    """Builds ordered unique (host, port, security) IMAP candidates strictly from provider + MX records (never unrelated providers)."""
    email = (email_address or "").strip().lower()
    dom = email.split("@")[-1] if "@" in email else ""
    prov = detect_mailbox_provider(email, provider, primary_host)
    candidates: List[tuple] = []

    def _add(h: str, p: int, sec: str):
        h_c = (h or "").strip()
        sec_c = (sec or "").strip().lower() or ("ssl" if int(p) == 993 else "starttls")
        item = (h_c, int(p), sec_c)
        if h_c and item not in candidates:
            candidates.append(item)

    if prov == "google":
        _add("imap.gmail.com", 993, "ssl")
        return candidates

    if prov == "microsoft365":
        _add("outlook.office365.com", 993, "ssl")
        _add("imap-mail.outlook.com", 993, "ssl")
        return candidates

    if primary_host and primary_host.lower() not in ("graph.microsoft.com",):
        pp = int(primary_port or 993)
        if primary_security:
            _add(primary_host, pp, primary_security)
        if pp == 993:
            _add(primary_host, 993, "ssl")
            _add(primary_host, 143, "starttls")
        else:
            _add(primary_host, pp, "starttls")
            _add(primary_host, 993, "ssl")

    mx_hint = _safe_mx_hints(dom) if dom else {}
    if mx_hint.get("provider_hint") == "microsoft365":
        _add("outlook.office365.com", 993, "ssl")
        _add("imap-mail.outlook.com", 993, "ssl")
    elif mx_hint.get("provider_hint") == "google":
        _add("imap.gmail.com", 993, "ssl")
    elif mx_hint.get("imap_host"):
        ih = mx_hint["imap_host"]
        ip = int(mx_hint.get("imap_port") or 993)
        _add(ih, ip, "ssl" if ip == 993 else "starttls")
        if prov == "custom_smtp":
            _add(ih, 143 if ip == 993 else 993, "starttls" if ip == 993 else "ssl")

    if dom:
        for host_c in (f"mail.{dom}", f"imap.{dom}"):
            _add(host_c, 993, "ssl")
            _add(host_c, 143, "starttls")
    return candidates[:8]


def build_imap_candidates(email_address: str, provider: Optional[str] = None, primary_host: str = "", primary_port: int = 993) -> List[tuple]:
    """Builds ordered unique (host, port) IMAP SSL fallback candidates with MX prioritization."""
    seen: List[tuple] = []
    for h, p, _ in build_imap_transport_candidates(email_address, provider=provider, primary_host=primary_host, primary_port=primary_port):
        if (h, p) not in seen:
            seen.append((h, p))
    return seen[:8]


def compute_mailbox_health(mb: Dict[str, Any]) -> Dict[str, Any]:
    """
    Computes an honest health status from live transport connectivity and DNS (SPF/DKIM/DMARC).
    - Google/Gmail: supports Apps Script Webhook + SMTP + IMAP (unchanged).
    - Microsoft 365: supports per-user HTTPS Bridge / Webhook (Port 443) or Graph API / EWS (Port 443).
    - Custom SMTP: supports per-user HTTPS Bridge / Webhook (Port 443) or direct auto-port SMTP/IMAP.
    Never reports HEALTHY when connection checks failed or critical DNS records fail.
    """
    prov = (mb.get("provider") or "google").strip().lower()
    if prov == "gmail":
        prov = "google"
    smtp_ok = mb.get("smtp_ok")
    imap_ok = mb.get("imap_ok")
    graph_ok = mb.get("graph_ok")
    webhook_ok = mb.get("webhook_ok")
    webhook_url = (mb.get("webhook_url") or "").strip()
    dns_health = mb.get("dns_health") if isinstance(mb.get("dns_health"), dict) else {}
    last_tested = mb.get("last_tested_at") or ""
    last_error = (mb.get("last_test_error") or "").strip()

    has_env_relay = bool(
        prov == "google"
        and (
            (os.getenv("GMAIL_WEBHOOK_URL") or "").strip()
            or (os.getenv("OUTBOUND_RELAY_WEBHOOK_URL") or "").strip()
        )
    )
    relay_ready = bool((webhook_url and webhook_ok is not False) or has_env_relay)
    warnings: List[str] = []
    if isinstance(dns_health.get("warnings"), list):
        warnings.extend(str(w) for w in dns_health["warnings"] if w)
    if last_error:
        warnings.insert(0, last_error)

    crit_dns_missing = bool(dns_health.get("critical_missing")) or (
        dns_health.get("dmarc") is False or dns_health.get("spf") is False
    )

    if prov == "microsoft365":
        if webhook_url:
            if last_tested and webhook_ok is True:
                if crit_dns_missing:
                    return {
                        "health_state": "DNS_WARNING",
                        "health_label": "DNS WARNING",
                        "badge_class": "badge-warning",
                        "fallback_active": False,
                        "warnings": warnings or ["Critical DNS record (SPF or DMARC) missing."],
                    }
                return {
                    "health_state": "HEALTHY",
                    "health_label": "CONNECTED / HTTPS 443",
                    "badge_class": "badge-success",
                    "fallback_active": False,
                    "warnings": warnings,
                }
            if last_tested and webhook_ok is False:
                return {
                    "health_state": "ACTION_REQUIRED",
                    "health_label": "WEBHOOK ERR",
                    "badge_class": "badge-danger",
                    "fallback_active": False,
                    "warnings": warnings or ["HTTPS Bridge / Webhook endpoint test failed; verify Power Automate / Make URL."],
                }
            return {
                "health_state": "RELAY_ACTIVE",
                "health_label": "HTTPS 443 READY",
                "badge_class": "badge-accent",
                "fallback_active": False,
                "warnings": warnings,
            }
        https_ok = bool(graph_ok is True or mb.get("ews_ok") is True or (smtp_ok is True and imap_ok is True))
        has_oauth = bool(mb.get("has_oauth_token") or mb.get("oauth_access_token") or mb.get("oauth_refresh_token"))
        if last_tested and not https_ok:
            return {
                "health_state": "ACTION_REQUIRED",
                "health_label": "M365 AUTH / HTTPS ERR",
                "badge_class": "badge-danger",
                "fallback_active": False,
                "warnings": warnings or ["Microsoft 365 HTTPS (Port 443) Graph/EWS test failed; configure HTTPS Bridge / Webhook URL or OAuth."],
            }
        if crit_dns_missing:
            return {
                "health_state": "DNS_WARNING",
                "health_label": "DNS WARNING",
                "badge_class": "badge-warning",
                "fallback_active": False,
                "warnings": warnings or ["Critical DNS record (SPF or DMARC) missing."],
            }
        if (last_tested and https_ok) or has_oauth:
            return {
                "health_state": "HEALTHY",
                "health_label": "GRAPH 443 READY" if has_oauth or graph_ok else "HTTPS 443 READY",
                "badge_class": "badge-success",
                "fallback_active": False,
                "warnings": warnings,
            }
        return {
            "health_state": "UNVERIFIED",
            "health_label": "NEEDS TEST",
            "badge_class": "badge-muted",
            "fallback_active": False,
            "warnings": warnings or ["Add an HTTPS Bridge / Webhook URL or run Test to verify Microsoft 365."],
        }

    if prov == "custom_smtp":
        if webhook_url:
            if last_tested and webhook_ok is True:
                if crit_dns_missing:
                    return {
                        "health_state": "DNS_WARNING",
                        "health_label": "DNS WARNING",
                        "badge_class": "badge-warning",
                        "fallback_active": False,
                        "warnings": warnings or ["Critical DNS record (SPF or DMARC) missing."],
                    }
                return {
                    "health_state": "HEALTHY",
                    "health_label": "CONNECTED / HTTPS 443",
                    "badge_class": "badge-success",
                    "fallback_active": False,
                    "warnings": warnings,
                }
            if last_tested and webhook_ok is False:
                return {
                    "health_state": "ACTION_REQUIRED",
                    "health_label": "WEBHOOK ERR",
                    "badge_class": "badge-danger",
                    "fallback_active": False,
                    "warnings": warnings or ["HTTPS Bridge / Webhook endpoint test failed; verify relay URL."],
                }
            return {
                "health_state": "RELAY_ACTIVE",
                "health_label": "HTTPS 443 READY",
                "badge_class": "badge-accent",
                "fallback_active": False,
                "warnings": warnings,
            }
        if last_tested:
            if smtp_ok is False and imap_ok is False:
                return {
                    "health_state": "ACTION_REQUIRED",
                    "health_label": "PORT / AUTH FAILED",
                    "badge_class": "badge-danger",
                    "fallback_active": False,
                    "warnings": warnings or ["Both SMTP and IMAP auto-port checks failed."],
                }
            if smtp_ok is False or imap_ok is False:
                return {
                    "health_state": "DEGRADED",
                    "health_label": "PARTIAL CONN ERR",
                    "badge_class": "badge-warning",
                    "fallback_active": False,
                    "warnings": warnings or ["Partial connectivity issue detected on Custom SMTP/IMAP."],
                }
        if crit_dns_missing:
            return {
                "health_state": "DNS_WARNING",
                "health_label": "DNS WARNING",
                "badge_class": "badge-warning",
                "fallback_active": False,
                "warnings": warnings or ["Critical DNS record (SPF or DMARC) missing."],
            }
        if last_tested and smtp_ok is True and imap_ok is True:
            return {
                "health_state": "HEALTHY",
                "health_label": "HEALTHY",
                "badge_class": "badge-success",
                "fallback_active": False,
                "warnings": warnings,
            }
        return {
            "health_state": "UNVERIFIED",
            "health_label": "NEEDS TEST",
            "badge_class": "badge-muted",
            "fallback_active": False,
            "warnings": warnings or ["Run Test to auto-detect SMTP/IMAP ports and verify DNS deliverability."],
        }

    if last_tested:
        if (smtp_ok is False and not relay_ready) and imap_ok is False:
            return {
                "health_state": "ACTION_REQUIRED",
                "health_label": "AUTH / CONN FAILED",
                "badge_class": "badge-danger",
                "fallback_active": False,
                "warnings": warnings or ["Both SMTP and IMAP checks failed; configure relay or verify credentials."],
            }
        if smtp_ok is False and relay_ready:
            return {
                "health_state": "RELAY_ACTIVE",
                "health_label": "RELAY FALLBACK",
                "badge_class": "badge-warning",
                "fallback_active": True,
                "warnings": warnings or ["Direct SMTP blocked/disabled; HTTPS relay fallback is active."],
            }
        if smtp_ok is False or imap_ok is False or (webhook_url and webhook_ok is False):
            return {
                "health_state": "DEGRADED",
                "health_label": "DEGRADED",
                "badge_class": "badge-warning",
                "fallback_active": relay_ready,
                "warnings": warnings or ["Partial connectivity issue detected on SMTP/IMAP."],
            }

    if crit_dns_missing:
        return {
            "health_state": "DNS_WARNING",
            "health_label": "DNS WARNING",
            "badge_class": "badge-warning",
            "fallback_active": relay_ready,
            "warnings": warnings or ["Critical DNS record (SPF or DMARC) missing."],
        }

    if last_tested and smtp_ok is True and imap_ok is True:
        return {
            "health_state": "HEALTHY",
            "health_label": "HEALTHY",
            "badge_class": "badge-success",
            "fallback_active": False,
            "warnings": warnings,
        }

    if webhook_url:
        return {
            "health_state": "RELAY_ACTIVE",
            "health_label": "WEBHOOK READY",
            "badge_class": "badge-accent",
            "fallback_active": True,
            "warnings": warnings,
        }

    return {
        "health_state": "UNVERIFIED",
        "health_label": "NEEDS TEST",
        "badge_class": "badge-muted",
        "fallback_active": has_env_relay,
        "warnings": warnings or ["Run Test to verify SMTP, IMAP, and DNS deliverability."],
    }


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
                # True round-robin rotation: balance by lowest sent_today first, then least-recently-used last_sent_at
                eligible.sort(
                    key=lambda m: (
                        0 if (m.get("workspace_mode") or "google") == (w_mode or "google") else 1,
                        int(m.get("sent_today", 0)),
                        str(m.get("last_sent_at") or ""),
                        str(m.get("email_address", "")),
                    )
                )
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
                       COALESCE(provider, '') as provider,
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

    def find_fallback_mailboxes(
        self,
        exclude_ids: Optional[List[str]] = None,
        operator_id: Optional[str] = None,
        owner_username: Optional[str] = None,
        tenant_id: Optional[str] = None,
        workspace_mode: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Returns alternate active mailboxes with remaining daily quota owned strictly by the
        same operator/tenant when the primary mailbox encounters auth/SMTP/port blocks.
        Prefers webhook-configured or healthy-verified mailboxes first.
        """
        excluded = {str(x).strip().lower() for x in (exclude_ids or []) if x}
        t_id = (tenant_id or "").strip()
        owner = (owner_username or "").strip().lower()
        op_id = (operator_id or "").strip()
        w_mode = (workspace_mode or "").strip().lower() or None

        candidates: List[Dict[str, Any]] = []
        seen_keys = set()

        try:
            from database.mongo_engine import get_mongo_engine
            mongo = get_mongo_engine()
            if mongo and mongo.db is not None:
                user_ctx = {
                    "role": "admin" if owner in ("admin", "h.huddair") else "operator",
                    "id": op_id,
                    "tenant_id": t_id or op_id,
                    "username": owner,
                }
                # First try matching mode, then user's broader active pool if cross-mode fallback needed
                for mode_arg in ([w_mode, None] if w_mode else [None]):
                    for mb in mongo.find_mailboxes(
                        current_user=user_ctx,
                        operator_id=op_id or None,
                        include_secrets=True,
                        workspace_mode=mode_arg,
                    ):
                        mb_id = str(mb.get("id") or mb.get("mailbox_id") or "")
                        em = (mb.get("email_address") or "").strip().lower()
                        if not mb_id or mb_id.lower() in excluded or em in excluded:
                            continue
                        if int(mb.get("is_active", 1)) != 1 or int(mb.get("sent_today", 0)) >= int(mb.get("daily_limit", 45)):
                            continue
                        if mb_id not in seen_keys:
                            seen_keys.add(mb_id)
                            candidates.append(mb)
        except Exception:
            pass

        with self.db.get_connection() as conn:
            self._reset_quotas_if_new_day(conn)
            q = """
                SELECT id, email_address, display_name, domain, daily_limit, sent_today,
                       operator_id, owner_username, smtp_host, smtp_port, smtp_username, smtp_password,
                       imap_host, imap_port, imap_username, imap_password,
                       COALESCE(webhook_url, '') as webhook_url,
                       COALESCE(tenant_id, operator_id) as tenant_id,
                       COALESCE(provider, '') as provider,
                       COALESCE(workspace_mode, 'google') as workspace_mode
                FROM mailbox_rotator
                WHERE is_active = 1 AND sent_today < daily_limit
            """
            params: List[Any] = []
            if t_id or owner or op_id:
                q += " AND (tenant_id = ? OR lower(owner_username) = ? OR operator_id = ?)"
                params.extend([t_id or op_id, owner or t_id, op_id or t_id])
            for r in conn.execute(q, params).fetchall():
                mb = dict(r)
                mb_id = str(mb.get("id") or "")
                em = (mb.get("email_address") or "").strip().lower()
                if not mb_id or mb_id.lower() in excluded or em in excluded:
                    continue
                if mb_id not in seen_keys:
                    seen_keys.add(mb_id)
                    candidates.append(mb)

        def _score(m: Dict[str, Any]) -> tuple:
            has_wh = 0 if (m.get("webhook_url") or "").strip() else 1
            same_mode = 0 if (not w_mode or (m.get("workspace_mode") or "google").lower() in (w_mode, "all")) else 1
            smtp_ok = 0 if m.get("smtp_ok") is True else (2 if m.get("smtp_ok") is False else 1)
            return (has_wh, same_mode, smtp_ok, int(m.get("sent_today", 0)))

        candidates.sort(key=_score)
        return candidates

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
                    from .m365_graph import resolve_m365_defaults
                    enriched = []
                    for mmb in mongo_mailboxes:
                        safe_m = dict(mmb)
                        safe_m["provider"] = detect_mailbox_provider(
                            safe_m.get("email_address", ""),
                            safe_m.get("provider"),
                            safe_m.get("smtp_host", ""),
                            safe_m.get("webhook_url", ""),
                        )
                        safe_m["workspace_mode"] = (safe_m.get("workspace_mode") or "google").strip().lower()
                        safe_m.setdefault("inbound_webhook_url", "")
                        if safe_m["provider"] == "microsoft365":
                            m365_defs = resolve_m365_defaults(safe_m.get("email_address", ""), safe_m)
                            safe_m["oauth_client_id"] = m365_defs["oauth_client_id"]
                            safe_m["oauth_tenant_id"] = m365_defs["oauth_tenant_id"]
                            safe_m["has_oauth_client_secret"] = m365_defs["has_oauth_client_secret"]
                            safe_m["m365_oauth_configured"] = m365_defs["m365_oauth_configured"]
                        safe_m.update(compute_mailbox_health(safe_m))
                        enriched.append(safe_m)
                    return sorted(enriched, key=lambda x: (x.get("domain", ""), x.get("email_address", "")))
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
                       COALESCE(provider, '') as provider,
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
                                imap_host, imap_port, imap_username, imap_password, webhook_url,
                                provider, workspace_mode
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                            mb.get("webhook_url", ""),
                            mb.get("provider") or detect_mailbox_provider(mb_email, None, mb.get("smtp_host", ""), mb.get("webhook_url", "")),
                            (mb.get("workspace_mode") or "google").strip().lower(),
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
                safe_mb["has_oauth_token"] = bool(safe_mb.get("oauth_access_token") or safe_mb.get("oauth_refresh_token"))
                safe_mb["smtp_password"] = ""
                safe_mb["imap_password"] = ""
                safe_mb["oauth_access_token"] = ""
                safe_mb["oauth_refresh_token"] = ""
                safe_mb["oauth_client_secret"] = ""
                safe_mb["provider"] = detect_mailbox_provider(
                    safe_mb.get("email_address", ""),
                    safe_mb.get("provider"),
                    safe_mb.get("smtp_host", ""),
                    safe_mb.get("webhook_url", ""),
                )
                if safe_mb["provider"] == "microsoft365":
                    from .m365_graph import resolve_m365_defaults
                    m365_defs = resolve_m365_defaults(safe_mb.get("email_address", ""), mb)
                    safe_mb["oauth_client_id"] = m365_defs["oauth_client_id"]
                    safe_mb["oauth_tenant_id"] = m365_defs["oauth_tenant_id"]
                    safe_mb["has_oauth_client_secret"] = m365_defs["has_oauth_client_secret"]
                    safe_mb["m365_oauth_configured"] = m365_defs["m365_oauth_configured"]
                safe_mb.update(compute_mailbox_health(safe_mb))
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
        oauth_client_id: str = "",
        oauth_client_secret: str = "",
        oauth_tenant_id: str = "",
        smtp_security: str = "",
        imap_security: str = "",
        inbound_webhook_url: str = "",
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

        eff_provider_check = detect_mailbox_provider(email, provider, smtp_host, webhook_url=webhook_url)
        validate_mailbox_provider_email_isolation(
            email_address=email,
            provider=eff_provider_check,
            smtp_host=smtp_host,
            imap_host=imap_host,
            webhook_url=webhook_url,
        )
        # Strip stale cross-provider host artifacts before resolving defaults
        if eff_provider_check != "google":
            if "gmail.com" in (smtp_host or "").lower():
                smtp_host = ""
            if "gmail.com" in (imap_host or "").lower():
                imap_host = ""

        prov_defs = resolve_provider_defaults(
            email_address=email,
            provider=provider,
            smtp_host=smtp_host,
            smtp_port=smtp_port,
            imap_host=imap_host,
            imap_port=imap_port,
            webhook_url=webhook_url,
        )
        eff_provider = prov_defs["provider"]
        eff_webhook = (webhook_url or "").strip()
        eff_inbound_wh = (inbound_webhook_url or "").strip()
        eff_smtp_host = prov_defs["smtp_host"]
        eff_smtp_port = int(prov_defs["smtp_port"] or 587)
        eff_smtp_sec = (smtp_security or "").strip().lower() or ("ssl" if eff_smtp_port == 465 else ("https" if eff_smtp_port == 443 else "starttls"))
        eff_smtp_user = smtp_username.strip() or email
        eff_imap_host = prov_defs["imap_host"]
        eff_imap_port = int(prov_defs["imap_port"] or 993)
        eff_imap_sec = (imap_security or "").strip().lower() or ("ssl" if eff_imap_port == 993 else ("https" if eff_imap_port == 443 else "starttls"))
        eff_imap_user = imap_username.strip() or eff_smtp_user or email
        eff_imap_pwd = imap_password or smtp_password

        eff_oauth_client_id = (oauth_client_id or "").strip()
        eff_oauth_tenant_id = (oauth_tenant_id or "").strip()
        eff_oauth_client_secret = (oauth_client_secret or "").strip()
        if eff_provider == "microsoft365":
            from .m365_graph import resolve_m365_defaults
            m365_defs = resolve_m365_defaults(email, {
                "oauth_client_id": eff_oauth_client_id,
                "oauth_tenant_id": eff_oauth_tenant_id,
            })
            if not eff_oauth_client_id:
                eff_oauth_client_id = m365_defs["oauth_client_id"]
            if not eff_oauth_tenant_id:
                eff_oauth_tenant_id = m365_defs["oauth_tenant_id"]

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
                eff_webhook, eff_provider, w_mode
            ))
            conn.commit()

        dns_health: Dict[str, Any] = {}
        if not (os.getenv("PYTEST_CURRENT_TEST") or os.getenv("NEXUS_TEST_MODE")):
            try:
                from .mx_verifier import check_sender_dns_health
                dns_health = check_sender_dns_health(email, timeout=2)
            except Exception:
                dns_health = {}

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
                        "provider_hint": prov_defs.get("provider_hint", eff_provider),
                        "mx_host": prov_defs.get("mx_host", ""),
                        "workspace_mode": w_mode,
                        "smtp_host": eff_smtp_host,
                        "smtp_port": eff_smtp_port,
                        "smtp_security": eff_smtp_sec,
                        "smtp_username": eff_smtp_user,
                        "smtp_password": smtp_password,
                        "imap_host": eff_imap_host,
                        "imap_port": eff_imap_port,
                        "imap_security": eff_imap_sec,
                        "imap_username": eff_imap_user,
                        "imap_password": eff_imap_pwd,
                        "webhook_url": eff_webhook,
                        "inbound_webhook_url": eff_inbound_wh,
                        "oauth_client_id": eff_oauth_client_id,
                        "oauth_client_secret": eff_oauth_client_secret,
                        "oauth_tenant_id": eff_oauth_tenant_id,
                        "transport_mode": (
                            ("M365_WEBHOOK_443" if eff_webhook else "M365_HTTPS_443")
                            if eff_provider == "microsoft365"
                            else (("CUSTOM_WEBHOOK_443" if eff_webhook else "AUTO_SMTP_IMAP") if eff_provider == "custom_smtp" else "GMAIL_WEBHOOK_OR_SMTP")
                        ),
                        "dns_health": dns_health,
                        "created_at": datetime.now(timezone.utc).isoformat()
                    }},
                    upsert=True
                )
        except Exception:
            pass

        res_payload = {
            "id": mb_id,
            "tenant_id": t_id,
            "email_address": email,
            "display_name": display_name.strip(),
            "domain": dom,
            "daily_limit": daily_limit,
            "operator_id": operator_id,
            "owner_username": owner,
            "provider": eff_provider,
            "provider_hint": prov_defs.get("provider_hint", eff_provider),
            "mx_host": prov_defs.get("mx_host", ""),
            "workspace_mode": w_mode,
            "smtp_host": eff_smtp_host,
            "smtp_port": eff_smtp_port,
            "smtp_security": eff_smtp_sec,
            "imap_host": eff_imap_host,
            "imap_port": eff_imap_port,
            "imap_security": eff_imap_sec,
            "webhook_url": eff_webhook,
            "inbound_webhook_url": eff_inbound_wh,
            "transport_mode": (
                ("M365_WEBHOOK_443" if eff_webhook else "M365_HTTPS_443")
                if eff_provider == "microsoft365"
                else (("CUSTOM_WEBHOOK_443" if eff_webhook else "AUTO_SMTP_IMAP") if eff_provider == "custom_smtp" else "GMAIL_WEBHOOK_OR_SMTP")
            ),
            "dns_health": dns_health,
        }
        res_payload.update(compute_mailbox_health(res_payload))
        return res_payload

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
