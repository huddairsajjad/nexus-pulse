"""
H.Huddair's Nexus-Pulse - Level 1
Pipeline Orchestrator: Autonomous Multi-Agent B2B Lead Engine Core
Chains Anti-Theft Licensing -> Dynamic Config -> Native Localization
-> Deep Scraper & Priority Finder -> Deduplication Shield
-> Zero-Bounce Hygiene Shield -> Category Vault & Local Backup
"""

import asyncio
from datetime import datetime, timezone
from typing import Dict, List, Any, Optional

from security.machine_fingerprint import generate_machine_fingerprint
from security.license_validator import enforce_security_boundary
from config.config_manager import get_config
from core.agents.localization_engine import LocalizationEngine
from core.agents.scraper_agent import DeepScraperAgent
from core.agents.priority_finder import PriorityEmailFinder
from core.hygiene.zero_bounce_shield import get_hygiene_shield
from database.deduplication_shield import get_dedup_shield
from vault.vault_manager import get_vault_manager
from core.models import Lead, HygieneStatus, EmailTier
from core.outreach.blacklist_manager import get_blacklist_manager, is_public_email_domain
from core.outreach.reply_listener import get_reply_listener
from core.hygiene.lead_validator import LeadValidationFilter
from database.db_engine import get_db_engine


class NexusPulseOrchestrator:
    """
    Central Coordinator for Level 1 Autonomous Lead Operations.
    """

    def __init__(self, bypass_license_check: bool = False):
        self.config = get_config()
        self.mf = generate_machine_fingerprint()
        self.machine_id = self.mf["machine_id"]

        # 1. Anti-Theft Licensing Enforcement
        if not bypass_license_check:
            self.license_info = enforce_security_boundary(self.machine_id)
        else:
            self.license_info = {"status": "BYPASS_TEST"}

        # Initialize Subsystems
        self.localization = LocalizationEngine()
        self.scraper = DeepScraperAgent(timeout_seconds=float(self.config.get("crawler.request_timeout_seconds", 12.0)))
        self.hygiene = get_hygiene_shield()
        self.dedup = get_dedup_shield()
        self.vault = get_vault_manager()
        self.blacklist = get_blacklist_manager()
        self.reply_listener = get_reply_listener()
        self.db = get_db_engine()

    def get_system_status(self) -> Dict[str, Any]:
        """Provides holistic telemetry on system state, security, and storage."""
        vault_stats = self.vault.get_vault_statistics()
        dedup_stats = self.dedup.get_shield_stats()
        cfg = self.config.as_dict()

        return {
            "status": "OPERATIONAL",
            "tier": "Level-1-Enterprise",
            "machine_id": self.machine_id,
            "license": {
                "active": True,
                "client": self.license_info.get("client_name", "Authorized"),
                "tier": self.license_info.get("tier", "Enterprise")
            },
            "active_target": {
                "country": self.config.target_country,
                "city": self.config.target_city,
                "niche": self.config.industry_niche,
                "ready_to_send": self.config.ready_to_send
            },
            "vault_metrics": vault_stats,
            "dedup_metrics": dedup_stats
        }

    def process_and_preserve_lead(
        self,
        raw_lead: Lead,
        operator_id: Optional[str] = None,
        owner_username: Optional[str] = None,
        dedup_by_email_only: bool = False,
        defer_export: bool = False,
        tenant_id: Optional[str] = None,
        preverified_mx_ok: bool = False,
    ) -> Dict[str, Any]:
        """
        Takes a raw scraped Lead, applies Blacklist and Suppression checks,
        drops junk domains (wixpress.com, sentry-next.wixpress.com, sentry.io) and invalid prefixes,
        applies Deduplication Shield (per user; email-only when multi-email extracting per domain),
        runs Zero-Bounce Hygiene Shield, and archives to Category Vault with tenant operator_id and owner_username.
        """
        owner = (owner_username or "").strip().lower()
        op_id = (operator_id or "").strip()

        # 0. Junk Domain & System Prefix Hygiene Drop
        if LeadValidationFilter.is_junk_domain(raw_lead.domain):
            return {
                "success": False,
                "reason": "JUNK_DOMAIN_DROPPED",
                "details": f"Lead domain '{raw_lead.domain}' dropped as junk/tracker domain",
                "lead_domain": raw_lead.domain,
                "primary_email": raw_lead.primary_email
            }

        is_em_valid, clean_em, em_reason = LeadValidationFilter.sanitize_and_validate_email(
            raw_lead.primary_email, raw_lead.domain
        )
        if not is_em_valid:
            return {
                "success": False,
                "reason": "INVALID_EMAIL_PREFIX",
                "details": em_reason,
                "lead_domain": raw_lead.domain,
                "primary_email": raw_lead.primary_email
            }
        raw_lead.primary_email = clean_em

        # Clean company name
        raw_lead.company_name = LeadValidationFilter.clean_company_name(
            raw_lead.company_name, raw_lead.domain
        )

        # 1. Global Blacklist Check
        is_bl, bl_reason = self.blacklist.is_domain_blacklisted(raw_lead.domain)
        if is_bl:
            return {
                "success": False,
                "reason": "BLACKLIST_BLOCKED",
                "details": bl_reason,
                "lead_domain": raw_lead.domain,
                "primary_email": raw_lead.primary_email
            }

        lead_mode_scope = (getattr(raw_lead, "workspace_mode", None) or (raw_lead.metadata or {}).get("workspace_mode") or "").strip().lower() or None

        # 2. Pipeline, Sent History & Blacklist Deduplication Guard (scoped to this user & workspace_mode)
        with self.db.get_connection() as conn:
            is_dup_guard, guard_reason = LeadValidationFilter.is_lead_duplicate_or_blacklisted(
                raw_lead.primary_email, conn, domain=raw_lead.domain,
                owner_username=owner, operator_id=op_id, workspace_mode=lead_mode_scope,
            )
            if is_dup_guard:
                return {
                    "success": False,
                    "reason": "DEDUPLICATION_BLOCKED",
                    "details": guard_reason,
                    "lead_domain": raw_lead.domain,
                    "primary_email": raw_lead.primary_email
                }

        # 3. Suppression & DNC Opt-Out Check (scoped per user when provided)
        if (
            self.reply_listener.is_suppressed(raw_lead.primary_email, operator_id=op_id, owner_username=owner)
            or self.reply_listener.is_suppressed(raw_lead.domain, operator_id=op_id, owner_username=owner)
        ):
            return {
                "success": False,
                "reason": "SUPPRESSION_BLOCKED",
                "details": "Lead domain or email is in Global Suppression List",
                "lead_domain": raw_lead.domain,
                "primary_email": raw_lead.primary_email
            }

        # 3b. Deduplication Shield & MongoDB Unique Index Check (per user & workspace_mode; email-only when multi-email loop)
        try:
            from database.mongo_engine import get_mongo_engine
            mongo = get_mongo_engine()
            if mongo.is_duplicate(
                domain=raw_lead.domain,
                email=raw_lead.primary_email,
                owner_username=owner,
                operator_id=op_id,
                check_domain=not dedup_by_email_only,
                workspace_mode=lead_mode_scope,
            ):
                return {
                    "success": False,
                    "reason": "DEDUPLICATION_BLOCKED",
                    "details": f"Lead domain '{raw_lead.domain}' or email '{raw_lead.primary_email}' already indexed in MongoDB ({lead_mode_scope or 'default'})",
                    "lead_domain": raw_lead.domain,
                    "primary_email": raw_lead.primary_email
                }
        except Exception:
            pass

        is_dup, dup_reason = self.dedup.is_entity_duplicate(
            domain=raw_lead.domain,
            email=raw_lead.primary_email,
            company_name=raw_lead.company_name,
            owner_username=owner,
            check_domain=not dedup_by_email_only,
            check_company=not dedup_by_email_only,
            workspace_mode=lead_mode_scope,
        )

        if is_dup:
            return {
                "success": False,
                "reason": "DEDUPLICATION_BLOCKED",
                "details": dup_reason,
                "lead_domain": raw_lead.domain,
                "primary_email": raw_lead.primary_email
            }

        # 4. Zero-Bounce 3-Stage Hygiene Shield (fast-path when MX already verified outside lock & cloud port 25 closed)
        from core.models import HygieneReport
        if preverified_mx_ok and not self.hygiene.is_port_25_available():
            s1_ok, s1_disp, s1_msg = self.hygiene.verify_stage_1_syntax(raw_lead.primary_email)
            if not s1_ok or s1_disp:
                hygiene_report = HygieneReport(
                    email=raw_lead.primary_email,
                    status=HygieneStatus.DISPOSABLE_BLOCKED if s1_disp else HygieneStatus.SYNTAX_INVALID,
                    syntax_valid=s1_ok,
                    is_disposable=s1_disp,
                    mx_found=False,
                    smtp_diagnostic_message=s1_msg,
                )
            else:
                em_dom = raw_lead.primary_email.split("@")[-1]
                hygiene_report = HygieneReport(
                    email=raw_lead.primary_email,
                    status=HygieneStatus.VERIFIED,
                    syntax_valid=True,
                    is_disposable=False,
                    mx_found=True,
                    mx_records=[em_dom],
                    smtp_diagnostic_message="Verified via Stage 1 RFC5322 + cached DNS MX pre-check (cloud port-25 fast path)",
                )
        else:
            hygiene_report = self.hygiene.validate_lead_email(raw_lead.primary_email)
        raw_lead.hygiene_report = hygiene_report

        # If primary email fails syntax or has no MX, try secondary emails only when not in explicit per-email loop
        if hygiene_report.status in (HygieneStatus.SYNTAX_INVALID, HygieneStatus.DOMAIN_NO_MX, HygieneStatus.SMTP_REJECTED):
            fallback_found = False
            if not dedup_by_email_only:
                for sec_candidate in raw_lead.all_emails[1:]:
                    alt_report = self.hygiene.validate_lead_email(sec_candidate.email)
                    if alt_report.status in (HygieneStatus.VERIFIED, HygieneStatus.SMTP_INDETERMINATE):
                        raw_lead.primary_email = sec_candidate.email
                        raw_lead.primary_email_tier = sec_candidate.tier
                        raw_lead.priority_score = sec_candidate.priority_score
                        raw_lead.hygiene_report = alt_report
                        fallback_found = True
                        break

            if not fallback_found:
                return {
                    "success": False,
                    "reason": "HYGIENE_FAILED",
                    "status": hygiene_report.status.value,
                    "diagnostic": hygiene_report.smtp_diagnostic_message,
                    "lead_domain": raw_lead.domain
                }

        # 5. Register in Deduplication Shield scoped to owner
        self.dedup.register_lead(
            raw_lead,
            status="VERIFIED",
            owner_username=owner,
            register_secondary_emails=not dedup_by_email_only,
        )

        t_id = (tenant_id or op_id or owner or "").strip()

        # 6. Store in Category Vault (optionally deferring heavy CSV/XLSX regen to batch end)
        store_res = self.vault.store_lead(
            raw_lead,
            operator_id=op_id,
            owner_username=owner,
            sync_spreadsheets=not defer_export,
            tenant_id=t_id,
        )

        # 7. Mirror lead to MongoDB with unique constraint indexing, 4 core fields, and workspace_mode isolation
        lead_mode = (getattr(raw_lead, "workspace_mode", None) or (raw_lead.metadata or {}).get("workspace_mode") or "google").strip().lower()
        phone_list = [str(p).strip() for p in (raw_lead.phone_numbers or []) if str(p).strip()]
        primary_phone = phone_list[0] if phone_list else "N/A"
        raw_site = (raw_lead.website_url or (f"https://{raw_lead.domain}" if raw_lead.domain else "")).strip()
        site_url = raw_site
        if raw_site:
            try:
                import urllib.parse as _up_orch
                _host = (_up_orch.urlparse(raw_site if "://" in raw_site else f"https://{raw_site}").netloc or "").split(":")[0].lower().lstrip("www.")
                if _host and is_public_email_domain(_host):
                    site_url = ""
            except Exception:
                pass
        try:
            from database.mongo_engine import get_mongo_engine
            mongo = get_mongo_engine()
            mongo.insert_lead({
                "lead_id": raw_lead.id,
                "domain": raw_lead.domain,
                "website_url": site_url,
                "primary_email": raw_lead.primary_email,
                "company_name": raw_lead.company_name,
                "phone_numbers": phone_list,
                "phone_number": primary_phone,
                "country": raw_lead.target_country,
                "city": raw_lead.target_city,
                "niche": raw_lead.industry_niche,
                "quality_tag": raw_lead.quality_tag,
                "priority_score": raw_lead.priority_score,
                "workspace_mode": lead_mode,
                "operator_id": op_id,
                "owner_username": owner,
                "tenant_id": t_id,
                "unsubscribed": False
            })
        except Exception:
            pass

        return {
            "success": True,
            "lead_id": raw_lead.id,
            "company_name": raw_lead.company_name,
            "primary_email": raw_lead.primary_email,
            "website_url": site_url,
            "phone_number": primary_phone,
            "phone_numbers": phone_list,
            "workspace_mode": lead_mode,
            "email_tier": raw_lead.primary_email_tier.value,
            "priority_score": raw_lead.priority_score,
            "quality_tag": raw_lead.quality_tag,
            "hygiene_status": raw_lead.hygiene_report.status.value if raw_lead.hygiene_report else "UNRATED",
            "tech_stack": raw_lead.tech_stack.raw_technologies,
            "partition_dir": store_res["partition_dir"],
            "json_path": store_res["json_path"],
            "csv_path": store_res["csv_path"],
            "xlsx_path": store_res["xlsx_path"],
            "operator_id": operator_id
        }

    def execute_targeted_pipeline(
        self,
        country: Optional[str] = None,
        city: Optional[str] = None,
        niche: Optional[str] = None,
        sample_targets: Optional[List[Dict[str, str]]] = None,
        operator_id: Optional[str] = None,
        owner_username: Optional[str] = None,
        tenant_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Executes a targeted search and processing run using localized queries.
        Preserves tenant data isolation via operator_id, owner_username, and tenant_id.
        """
        c_country = country or self.config.target_country
        c_city = city or self.config.target_city
        c_niche = niche or self.config.industry_niche

        # Generate localized native queries
        queries = self.localization.generate_localized_queries(c_country, c_city, c_niche)

        processed_leads: List[Dict[str, Any]] = []
        rejected_leads: List[Dict[str, Any]] = []

        # If target HTML/domains provided, process them
        if sample_targets:
            for item in sample_targets:
                if "html" in item:
                    lead = self.scraper.parse_html_content(
                        html_content=item["html"],
                        source_url=item.get("url", f"https://{item.get('domain', 'target.de')}"),
                        country=c_country,
                        city=c_city,
                        niche=c_niche
                    )
                else:
                    lead = None

                if lead:
                    result = self.process_and_preserve_lead(
                        lead,
                        operator_id=operator_id,
                        owner_username=owner_username,
                        tenant_id=tenant_id
                    )
                    if result["success"]:
                        processed_leads.append(result)
                    else:
                        rejected_leads.append(result)

        # Trigger consolidated multi-format backup export
        backup_res = self.vault.export_global_snapshot_backups(operator_id=operator_id, owner_username=owner_username)

        return {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "target": {"country": c_country, "city": c_city, "niche": c_niche},
            "localized_queries": queries,
            "leads_preserved_count": len(processed_leads),
            "leads_rejected_count": len(rejected_leads),
            "processed_leads": processed_leads,
            "rejected_leads": rejected_leads,
            "backup_exports": backup_res,
            "operator_id": operator_id
        }
