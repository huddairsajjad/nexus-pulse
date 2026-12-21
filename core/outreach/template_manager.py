"""
Nexus-Pulse Enterprise Build
Outreach Engine: Multi-Service Template Pool & Dynamic Industry Matching
Allows users/operators to compose, store, and manage custom service proposals with
variable interpolation ({{company_name}}, {{niche}}, {{country}}, {{city}}, {{unsubscribe_link}}).
Auto-matches target category to the corresponding user-defined template.
"""

import os
import re
import random
import urllib.parse
import uuid
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional
from database.db_engine import get_db_engine


class TemplateManager:
    """
    Manages custom user service proposals, dynamic niche-based template matching,
    and anti-spam deliverability sanitization.
    Guarantees no hardcoded message text is forced upon operators.
    """

    def __init__(self):
        self.db = get_db_engine()

    def analyze_spam_triggers(self, subject: str, body: str) -> Dict[str, Any]:
        """
        Primary-Inbox spam-trigger analyzer:
        Detects high-risk promotional words, ALL-CAPS words/subjects, excessive punctuation,
        dollar/currency hype, and embedded URLs that trigger Spam/Promotions tabs.
        """
        warnings: List[str] = []
        high_risk_words = [
            "100% free", "make money", "guaranteed profit", "risk-free", "buy now",
            "act now", "urgent response", "wire transfer", "no catch", "click here",
            "double your income", "winner", "cash bonus", "congratulations", "pure profit",
            "risk free", "free money", "earn $", "limited time", "exclusive offer",
            "special promotion", "order now", "lowest price", "dear sir/madam",
            "100% satisfied", "no obligation", "call immediately", "act immediately",
            "free trial", "click below", "limited offer", "special offer",
            "million dollars", "credit card", "earn money", "order today", "$$$",
        ]
        sub_lower = (subject or "").lower()
        body_lower = (body or "").lower()

        found_triggers = [p for p in high_risk_words if p in sub_lower or p in body_lower]
        if found_triggers:
            warnings.append(f"High-risk spam words detected: {', '.join(found_triggers[:3])}")

        urls_in_body = re.findall(r'https?://\S+|www\.\S+', body or "", re.IGNORECASE)
        excessive_links_warn = len(urls_in_body) >= 2
        if excessive_links_warn:
            warnings.append(f"Excessive links detected ({len(urls_in_body)} URLs) — keep cold outreach link-free or <= 1 plain link.")

        heavy_html_warn = bool(re.search(r'<(?:table|img|script|style|iframe|font|center)\b', body or "", re.IGNORECASE)) or len(re.findall(r'<[a-z][^>]*>', body or "", re.IGNORECASE)) >= 8
        if heavy_html_warn:
            warnings.append("Heavy HTML markup detected — use lightweight plain-text / minimal paragraph HTML for Primary Inbox.")

        missing_optout_warn = bool((body or "").strip()) and not bool(
            re.search(
                r"reply\s+['\"]?stop['\"]?|prefer\s+(?:not|i\s+don'?t)|not\s+follow\s+up|won'?t\s+follow\s+up|shouldn'?t\s+reach\s+out|isn'?t\s+(?:relevant|a\s+fit)|opt[- ]?out|unsubscribe",
                body_lower,
            )
        )
        if missing_optout_warn:
            warnings.append("Missing polite opt-out / no-follow-up closing line.")

        legacy_stop_warn = bool(re.search(r"reply\s+['\"]?stop['\"]?\s+to\s+opt\s+out|prefer\s+not\s+to\s+receive\s+future\s+emails", body_lower))
        if legacy_stop_warn:
            warnings.append("Legacy mass-mailer 'reply STOP to opt out' footer detected — triggers Gmail Spam filters.")

        template_subj_warn = "commercial estimation & tenders" in sub_lower
        if template_subj_warn:
            warnings.append("Generic 'Commercial Estimation & Tenders' template subject detected — use a short 1:1 subject line.")

        b2b_pitch_terms = ["estimating team", "tender packages", "bill-of-quantities", "bills of quantities", "bid estimates", "takeoffs", "outside estimating support"]
        matched_pitch_terms = [t for t in b2b_pitch_terms if t in body_lower]
        dense_pitch_warn = len(matched_pitch_terms) >= 3
        if dense_pitch_warn:
            warnings.append("Dense B2B cold-pitch phrasing detected — simplify to 1:1 conversational language.")

        if re.search(r'https?://|www\.', subject or "", re.IGNORECASE):
            warnings.append("Subject contains URL/link. Never include links in subject lines.")

        if re.search(r'(?:bit\.ly|tinyurl\.com|t\.co|goo\.gl|ow\.ly)/', body_lower):
            warnings.append("URL shortener detected in body — strongly penalized by spam filters.")

        if (subject or "").count("!") > 1:
            warnings.append("Subject contains multiple exclamation marks (!). Reduces inbox placement.")
        elif (subject or "").endswith("!"):
            warnings.append("Subject ends with '!'. Recommended: Professional period or no punctuation.")

        if (body or "").count("!") > 2:
            warnings.append("Body contains excessive exclamation marks (>2). Use conversational tone.")

        _allowed_caps = {"B2B", "MEP", "HVAC", "USA", "UK", "UAE", "API", "SAAS", "ROI", "PDF", "RFQ", "RFP", "BOQ", "LLC", "INC", "LTD", "BIM", "CAD", "AI", "CRM", "ERP", "STOP"}
        caps_words = [w for w in re.findall(r'\b[A-Z]{3,}\b', body or "") if w not in _allowed_caps]
        if len(caps_words) >= 3:
            warnings.append(f"Body contains multiple ALL-CAPS words ({', '.join(caps_words[:3])}). Avoid shouting.")

        letters = [c for c in (subject or "") if c.isalpha()]
        if len(letters) >= 8:
            upper_count = sum(1 for c in letters if c.isupper())
            if (upper_count / len(letters)) >= 0.6:
                warnings.append("Subject line is in ALL-CAPS. Cold filters block heavily capitalized headers.")

        score = max(
            0,
            100
            - (len(found_triggers) * 20)
            - (15 if excessive_links_warn else 0)
            - (15 if heavy_html_warn else 0)
            - (10 if missing_optout_warn else 0)
            - (15 if legacy_stop_warn else 0)
            - (10 if template_subj_warn else 0)
            - (15 if dense_pitch_warn else 0)
            - (15 if (subject or "").count("!") > 1 else 0)
            - (10 if len(caps_words) >= 3 else 0)
            - (25 if (len(letters) >= 8 and (upper_count / len(letters)) >= 0.6) else 0),
        )

        return {
            "score": score,
            "is_safe": len(warnings) == 0,
            "warnings": warnings,
            "triggers_found": found_triggers
        }

    def sanitize_content(self, subject: str, body: str) -> Dict[str, str]:
        """
        Auto-sanitizes high-risk formatting:
        - Strips URLs/links from subject lines
        - Normalizes excessive exclamation/question marks
        - Converts ALL-CAPS subjects (>60% uppercase) to Title Case
        """
        clean_subj = (subject or "").strip()
        clean_body = (body or "").strip()

        # Strip invisible zero-width spam characters & heavy HTML script/style tags if accidentally pasted
        clean_subj = re.sub(r'[\u200b-\u200d\ufeff]', '', clean_subj).strip()
        clean_body = re.sub(r'[\u200b-\u200d\ufeff]', '', clean_body)
        clean_body = re.sub(r'<(?:script|style)[^>]*>.*?</(?:script|style)>', '', clean_body, flags=re.IGNORECASE | re.DOTALL)

        # Strip fake reply/forward prefixes accidentally used on initial cold subjects
        clean_subj = re.sub(r'^(?:(?:re|fw|fwd)\s*:\s*)+', '', clean_subj, flags=re.IGNORECASE).strip()

        # Neutralize legacy automated mass-mailer opt-out boilerplate into natural 1:1 closing
        clean_body = re.sub(
            r"\n*-{3,}\s*\n*If you prefer not to receive future emails,?\s*please reply\s+['\"]?STOP['\"]?\s+to opt out\.?",
            "\n\nLet me know if you'd prefer I not follow up.",
            clean_body,
            flags=re.IGNORECASE,
        ).strip()
        clean_body = re.sub(r'\n{3,}', '\n\n', clean_body)

        # Strip links from subject & currency hype ($$$) from subject/body
        clean_subj = re.sub(r'https?://\S+|www\.\S+', '', clean_subj, flags=re.IGNORECASE).strip()
        clean_subj = re.sub(r'\${2,}', '$', clean_subj)
        clean_body = re.sub(r'\${2,}', '$', clean_body)

        # Normalize multiple ! and ?
        clean_subj = re.sub(r'!{2,}', '.', clean_subj).rstrip('!')
        clean_body = re.sub(r'!{2,}', '.', clean_body)
        clean_subj = re.sub(r'\?{2,}', '?', clean_subj)
        clean_body = re.sub(r'\?{2,}', '?', clean_body)

        # Normalize ALL-CAPS subjects
        letters = [c for c in clean_subj if c.isalpha()]
        if len(letters) >= 8:
            upper_count = sum(1 for c in letters if c.isupper())
            if (upper_count / len(letters)) >= 0.6:
                clean_subj = clean_subj.title()

        # Normalize ALL-CAPS shouting words inside body (preserving standard B2B acronyms)
        _keep_acronyms = {
            "B2B", "MEP", "HVAC", "USA", "UK", "UAE", "API", "SAAS", "ROI", "PDF", "RFQ", "RFP",
            "BOQ", "LLC", "INC", "LTD", "BIM", "CAD", "CRM", "ERP", "OSHA", "LEED", "ISO", "ASAP",
            "STOP", "EST", "CST", "MST", "PST", "GMT", "UTC", "USD", "GBP", "EUR", "AED",
        }
        clean_body = re.sub(
            r'\b([A-Z]{4,})\b',
            lambda m: m.group(1) if m.group(1) in _keep_acronyms else m.group(1).lower(),
            clean_body,
        )

        return {"subject": clean_subj, "body": clean_body}

    @staticmethod
    def resolve_spintax(text: str, seed: Optional[str] = None) -> str:
        """Resolves {option1|option2|option3} spintax patterns deterministically/randomly (FIX-SPAM)."""
        if not text or "{" not in text:
            return text
        import random
        rng = random.Random(seed) if seed is not None else random
        pattern = re.compile(r"\{([^{}]*\|[^{}]*)\}")
        out = text
        for _ in range(5):
            if not pattern.search(out):
                break
            out = pattern.sub(lambda m: rng.choice(m.group(1).split("|")), out)
        return out

    def get_templates(
        self,
        operator_id: Optional[str] = None,
        owner_username: Optional[str] = None,
        tenant_id: Optional[str] = None,
        is_admin: bool = False,
        current_user: Optional[Dict[str, Any]] = None,
        workspace_mode: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Lists custom templates for an operator/user or global templates with strict tenant_id isolation.
        Reads live from MongoDB Atlas first across Railway container redeployments,
        merging with SQLite local cache so all templates persist and remain visible.
        """
        owner = (owner_username or "").strip().lower()
        t_id = (tenant_id or "").strip()
        if not owner and operator_id:
            try:
                with self.db.get_connection() as u_conn:
                    u_row = u_conn.execute("SELECT username FROM users WHERE id = ?", (operator_id,)).fetchone()
                    if u_row and u_row[0]:
                        owner = u_row[0].strip().lower()
            except Exception:
                pass
        op_id = (operator_id or "").strip()

        mongo_templates = []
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
                mongo_templates = mongo.find_templates(
                    current_user=user_ctx,
                    operator_id=None,
                    workspace_mode=workspace_mode,
                )
                if mongo.is_live_mongo():
                    return sorted(mongo_templates, key=lambda x: (not x.get("is_default", 0), x.get("title", "")))
        except Exception:
            pass

        with self.db.get_connection() as conn:
            if is_admin and not op_id:
                rows = conn.execute("""
                    SELECT id, operator_id, owner_username, title, niche, subject_template, body_template,
                           is_default, created_at, updated_at, COALESCE(tenant_id, operator_id) as tenant_id
                    FROM service_templates
                    WHERE (
                        tenant_id IN (?, 'admin', 'global', '') OR tenant_id IS NULL OR
                        lower(owner_username) IN (?, 'admin', '') OR owner_username IS NULL OR
                        operator_id IN (?, 'admin', 'global', '') OR operator_id IS NULL
                    )
                    ORDER BY is_default DESC, title ASC
                """, (t_id or "admin", owner or "admin", op_id or "admin")).fetchall()
            elif t_id:
                rows = conn.execute("""
                    SELECT id, operator_id, owner_username, title, niche, subject_template, body_template,
                           is_default, created_at, updated_at, COALESCE(tenant_id, operator_id) as tenant_id
                    FROM service_templates
                    WHERE (tenant_id = ? OR lower(owner_username) = ? OR operator_id = ?)
                    ORDER BY is_default DESC, title ASC
                """, (t_id, owner or t_id, op_id or t_id)).fetchall()
            elif owner and op_id:
                rows = conn.execute("""
                    SELECT id, operator_id, owner_username, title, niche, subject_template, body_template,
                           is_default, created_at, updated_at, COALESCE(tenant_id, operator_id) as tenant_id
                    FROM service_templates
                    WHERE (lower(owner_username) = ? OR operator_id = ?)
                    ORDER BY is_default DESC, title ASC
                """, (owner, op_id)).fetchall()
            elif owner:
                rows = conn.execute("""
                    SELECT id, operator_id, owner_username, title, niche, subject_template, body_template,
                           is_default, created_at, updated_at, COALESCE(tenant_id, operator_id) as tenant_id
                    FROM service_templates
                    WHERE (lower(owner_username) = ?)
                    ORDER BY is_default DESC, title ASC
                """, (owner,)).fetchall()
            elif op_id:
                rows = conn.execute("""
                    SELECT id, operator_id, owner_username, title, niche, subject_template, body_template,
                           is_default, created_at, updated_at, COALESCE(tenant_id, operator_id) as tenant_id
                    FROM service_templates
                    WHERE (operator_id = ?)
                    ORDER BY is_default DESC, title ASC
                """, (op_id,)).fetchall()
            else:
                rows = conn.execute("""
                    SELECT id, operator_id, owner_username, title, niche, subject_template, body_template,
                           is_default, created_at, updated_at, COALESCE(tenant_id, operator_id) as tenant_id
                    FROM service_templates
                    ORDER BY operator_id ASC, is_default DESC, title ASC
                """).fetchall()

            sql_templates = [dict(r) for r in rows]

            # Sync any MongoDB templates into SQLite if missing
            now_str = datetime.now(timezone.utc).isoformat()
            for tpl in mongo_templates:
                t_id_val = tpl.get("id")
                t_title = tpl.get("title", "")
                if not any(st["id"] == t_id_val or st["title"] == t_title for st in sql_templates):
                    try:
                        conn.execute("""
                            INSERT OR REPLACE INTO service_templates (
                                id, operator_id, owner_username, tenant_id, title, niche,
                                subject_template, body_template, is_default, created_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """, (
                            t_id_val, tpl.get("operator_id", op_id), tpl.get("owner_username", owner),
                            tpl.get("tenant_id", t_id or op_id), t_title,
                            tpl.get("niche", "Commercial Construction"),
                            tpl.get("subject_template", ""), tpl.get("body_template", ""),
                            1 if tpl.get("is_default") else 0,
                            tpl.get("created_at", now_str), tpl.get("updated_at", now_str)
                        ))
                        conn.commit()
                    except Exception:
                        pass

        tpl_by_key = {}
        for mt in mongo_templates:
            tpl_by_key[mt["id"]] = mt
            tpl_by_key[mt["title"]] = mt

        for st in sql_templates:
            s_id = st["id"]
            s_title = st["title"]
            if s_id not in tpl_by_key and s_title not in tpl_by_key:
                tpl_by_key[s_id] = st

        final_tpl = []
        seen = set()
        for t in list(tpl_by_key.values()):
            k = t.get("id") or t.get("title")
            if k not in seen:
                seen.add(k)
                final_tpl.append(t)

        return sorted(final_tpl, key=lambda x: (not x.get("is_default", 0), x.get("title", "")))

    def get_template(self, template_id: str, tenant_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Retrieves a single template by ID, optionally verifying tenant_id."""
        with self.db.get_connection() as conn:
            row = conn.execute("""
                SELECT id, operator_id, owner_username, title, niche, subject_template, body_template,
                       is_default, created_at, updated_at, COALESCE(tenant_id, operator_id) as tenant_id
                FROM service_templates
                WHERE id = ?
            """, (template_id,)).fetchone()
            if row:
                d = dict(row)
                if tenant_id and d.get("tenant_id") and d["tenant_id"] not in (tenant_id, "global", "admin"):
                    return None
                return d

        # Fallback to persistent MongoDB
        try:
            from database.mongo_engine import get_mongo_engine
            from bson import ObjectId
            mongo = get_mongo_engine()
            if mongo and mongo.db is not None:
                or_conds = [{"id": template_id}, {"_id": template_id}]
                try:
                    if ObjectId.is_valid(template_id):
                        or_conds.append({"_id": ObjectId(template_id)})
                except Exception:
                    pass
                doc = mongo.db["service_templates"].find_one({"$or": or_conds})
                if doc:
                    doc.pop("_id", None)
                    if tenant_id and doc.get("tenant_id") and doc["tenant_id"] not in (tenant_id, "global", "admin"):
                        return None
                    return doc
        except Exception:
            pass
        return None

    def create_template(
        self,
        operator_id: str,
        title: str,
        niche: str,
        subject_template: str,
        body_template: str,
        is_default: bool = False,
        owner_username: Optional[str] = None,
        tenant_id: Optional[str] = None,
        workspace_mode: str = "google",
    ) -> Dict[str, Any]:
        """Creates a custom service proposal template with strict tenant + mode isolation and persistent storage."""
        clean_title = title.strip()
        clean_niche = niche.strip()
        clean_subj = subject_template.strip()
        clean_body = body_template.strip()
        owner = (owner_username or "").strip().lower()
        t_id_val = (tenant_id or operator_id or "").strip()
        eff_mode = (workspace_mode or "google").strip().lower()
        if eff_mode not in ("google", "bluebook", "linkedin", "all"):
            eff_mode = "google"

        if not owner and operator_id:
            try:
                with self.db.get_connection() as u_conn:
                    u_row = u_conn.execute("SELECT username FROM users WHERE id = ?", (operator_id,)).fetchone()
                    if u_row and u_row[0]:
                        owner = u_row[0].strip().lower()
            except Exception:
                pass

        if not clean_title or not clean_subj or not clean_body:
            raise ValueError("Title, subject template, and body template are required.")

        t_id = str(uuid.uuid4())
        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

        with self.db.get_connection() as conn:
            if is_default:
                if t_id_val:
                    conn.execute("""
                        UPDATE service_templates
                        SET is_default = 0
                        WHERE tenant_id = ? OR operator_id = ?
                    """, (t_id_val, operator_id))
                elif owner:
                    conn.execute("""
                        UPDATE service_templates
                        SET is_default = 0
                        WHERE lower(owner_username) = ? OR operator_id = ?
                    """, (owner, operator_id))
                else:
                    conn.execute("""
                        UPDATE service_templates
                        SET is_default = 0
                        WHERE operator_id = ?
                    """, (operator_id,))

            conn.execute("""
                INSERT INTO service_templates (
                    id, operator_id, owner_username, title, niche, subject_template, body_template,
                    is_default, created_at, updated_at, tenant_id, workspace_mode
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                t_id, operator_id, owner, clean_title, clean_niche, clean_subj, clean_body,
                1 if is_default else 0, now_str, now_str, t_id_val, eff_mode
            ))
            conn.commit()

        # Persist to MongoDB across container redeployments
        try:
            from database.mongo_engine import get_mongo_engine
            mongo = get_mongo_engine()
            if is_default:
                mongo.db["service_templates"].update_many(
                    {"tenant_id": t_id_val},
                    {"$set": {"is_default": False}}
                )
            mongo_doc = {
                "id": t_id,
                "operator_id": operator_id,
                "owner_username": owner,
                "tenant_id": t_id_val,
                "workspace_mode": eff_mode,
                "title": clean_title,
                "niche": clean_niche,
                "subject_template": clean_subj,
                "body_template": clean_body,
                "is_default": bool(is_default),
                "created_at": now_str,
                "updated_at": now_str
            }
            mongo.db["service_templates"].update_one(
                {"id": t_id},
                {"$set": mongo_doc},
                upsert=True
            )
        except Exception:
            pass

        return {
            "id": t_id,
            "operator_id": operator_id,
            "owner_username": owner,
            "tenant_id": t_id_val,
            "workspace_mode": eff_mode,
            "title": clean_title,
            "niche": clean_niche,
            "subject_template": clean_subj,
            "body_template": clean_body,
            "is_default": is_default,
            "created_at": now_str
        }

    def update_template(
        self,
        template_id: str,
        operator_id: Optional[str] = None,
        title: Optional[str] = None,
        niche: Optional[str] = None,
        subject_template: Optional[str] = None,
        body_template: Optional[str] = None,
        is_default: Optional[bool] = None,
        owner_username: Optional[str] = None,
        tenant_id: Optional[str] = None,
        is_admin: bool = False,
        workspace_mode: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Updates an existing proposal template with strict tenant isolation and persistent storage."""
        owner = (owner_username or "").strip().lower()
        t_id_val = (tenant_id or "").strip()

        if not owner and operator_id:
            try:
                with self.db.get_connection() as u_conn:
                    u_row = u_conn.execute("SELECT username FROM users WHERE id = ?", (operator_id,)).fetchone()
                    if u_row and u_row[0]:
                        owner = u_row[0].strip().lower()
            except Exception:
                pass

        with self.db.get_connection() as conn:
            row = conn.execute("SELECT id, operator_id, owner_username, tenant_id FROM service_templates WHERE id = ?", (template_id,)).fetchone()
            existing = dict(row) if row else None
            if not existing:
                try:
                    from database.mongo_engine import get_mongo_engine
                    mongo = get_mongo_engine()
                    if mongo and mongo.db is not None:
                        doc = mongo.db["service_templates"].find_one({"id": template_id})
                        if doc:
                            now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                            conn.execute("""
                                INSERT OR REPLACE INTO service_templates (
                                    id, operator_id, owner_username, tenant_id, title, niche,
                                    subject_template, body_template, is_default, created_at, updated_at
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """, (
                                template_id, doc.get("operator_id", ""), doc.get("owner_username", ""),
                                doc.get("tenant_id", ""), doc.get("title", ""), doc.get("niche", ""),
                                doc.get("subject_template", ""), doc.get("body_template", ""),
                                1 if doc.get("is_default") else 0, now_str, now_str
                            ))
                            conn.commit()
                            existing = conn.execute("SELECT id, operator_id, owner_username, tenant_id FROM service_templates WHERE id = ?", (template_id,)).fetchone()
                except Exception:
                    pass

            if not existing:
                raise ValueError("Template not found.")

            ex_owner = (existing["owner_username"] or "").strip().lower()
            ex_op = (existing["operator_id"] or "").strip()
            ex_tenant = (existing["tenant_id"] or ex_op).strip()

            is_owner = bool(
                is_admin or
                (operator_id and ex_op and ex_op == operator_id) or
                (owner and ex_owner and ex_owner == owner) or
                (t_id_val and ex_tenant and ex_tenant == t_id_val) or
                (operator_id and ex_tenant and ex_tenant == operator_id) or
                (t_id_val and ex_op and ex_op == t_id_val) or
                (operator_id == "admin")
            )
            if not is_owner:
                raise PermissionError("Unauthorized to modify this template.")

            fields = []
            values = []
            if title is not None:
                fields.append("title = ?"); values.append(title.strip())
            if niche is not None:
                fields.append("niche = ?"); values.append(niche.strip())
            if subject_template is not None:
                fields.append("subject_template = ?"); values.append(subject_template.strip())
            if body_template is not None:
                fields.append("body_template = ?"); values.append(body_template.strip())
            if workspace_mode is not None:
                from database.mongo_engine import normalize_workspace_mode
                fields.append("workspace_mode = ?"); values.append(normalize_workspace_mode(workspace_mode))
            if is_default is not None:
                if is_default:
                    if t_id_val:
                        conn.execute("UPDATE service_templates SET is_default = 0 WHERE tenant_id = ? OR operator_id = ?", (t_id_val, existing["operator_id"]))
                    elif owner:
                        conn.execute("UPDATE service_templates SET is_default = 0 WHERE lower(owner_username) = ? OR operator_id = ?", (owner, existing["operator_id"]))
                    else:
                        conn.execute("UPDATE service_templates SET is_default = 0 WHERE operator_id = ?", (existing["operator_id"],))
                fields.append("is_default = ?"); values.append(1 if is_default else 0)

            now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            fields.append("updated_at = ?"); values.append(now_str)

            values.append(template_id)
            conn.execute(f"UPDATE service_templates SET {', '.join(fields)} WHERE id = ?", values)
            conn.commit()

        # Update in persistent MongoDB
        try:
            from database.mongo_engine import get_mongo_engine
            mongo = get_mongo_engine()
            m_set: Dict[str, Any] = {"updated_at": now_str}
            if title is not None:
                m_set["title"] = title.strip()
            if niche is not None:
                m_set["niche"] = niche.strip()
            if subject_template is not None:
                m_set["subject_template"] = subject_template.strip()
            if body_template is not None:
                m_set["body_template"] = body_template.strip()
            if workspace_mode is not None:
                from database.mongo_engine import normalize_workspace_mode
                m_set["workspace_mode"] = normalize_workspace_mode(workspace_mode)
            if is_default is not None:
                if is_default:
                    mongo.db["service_templates"].update_many(
                        {"tenant_id": ex_tenant or t_id_val},
                        {"$set": {"is_default": False}}
                    )
                m_set["is_default"] = bool(is_default)
            mongo.db["service_templates"].update_one(
                {"id": template_id},
                {"$set": m_set}
            )
        except Exception:
            pass

        return {"id": template_id, "updated": True}

    def delete_template(
        self,
        template_id: str,
        operator_id: Optional[str] = None,
        owner_username: Optional[str] = None,
        tenant_id: Optional[str] = None,
        is_admin: bool = False
    ) -> bool:
        """Deletes a custom template with strict tenant isolation and persistent storage."""
        owner = (owner_username or "").strip().lower()
        t_id_val = (tenant_id or "").strip()

        if not owner and operator_id:
            try:
                with self.db.get_connection() as u_conn:
                    u_row = u_conn.execute("SELECT username FROM users WHERE id = ?", (operator_id,)).fetchone()
                    if u_row and u_row[0]:
                        owner = u_row[0].strip().lower()
            except Exception:
                pass
        with self.db.get_connection() as conn:
            row = conn.execute("SELECT id, operator_id, owner_username, tenant_id FROM service_templates WHERE id = ?", (template_id,)).fetchone()
            existing = dict(row) if row else None
            if not existing:
                try:
                    from database.mongo_engine import get_mongo_engine
                    from bson import ObjectId
                    mongo = get_mongo_engine()
                    if mongo and mongo.db is not None:
                        or_conds = [{"id": template_id}, {"_id": template_id}]
                        try:
                            if ObjectId.is_valid(template_id):
                                or_conds.append({"_id": ObjectId(template_id)})
                        except Exception:
                            pass
                        doc = mongo.db["service_templates"].find_one({"$or": or_conds})
                        if doc:
                            existing = {
                                "id": doc.get("id") or str(doc.get("_id")),
                                "operator_id": doc.get("operator_id", ""),
                                "owner_username": doc.get("owner_username", ""),
                                "tenant_id": doc.get("tenant_id", "")
                            }
                except Exception:
                    pass

            if not existing:
                return False

            ex_owner = (existing["owner_username"] or "").strip().lower()
            ex_op = (existing["operator_id"] or "").strip()
            ex_tenant = (existing["tenant_id"] or ex_op).strip()

            is_owner = bool(
                is_admin or
                (operator_id and ex_op and ex_op == operator_id) or
                (owner and ex_owner and ex_owner == owner) or
                (t_id_val and ex_tenant and ex_tenant == t_id_val) or
                (operator_id and ex_tenant and ex_tenant == operator_id) or
                (t_id_val and ex_op and ex_op == t_id_val) or
                (operator_id == "admin")
            )
            if not is_owner:
                raise PermissionError("Unauthorized to delete this template.")

            target_id = str(existing.get("id") or template_id)
            conn.execute("DELETE FROM service_templates WHERE id = ? OR id = ?", (template_id, target_id))
            conn.commit()

        # Delete from persistent MongoDB
        try:
            from database.mongo_engine import get_mongo_engine
            from bson import ObjectId
            mongo = get_mongo_engine()
            if mongo and mongo.db is not None:
                del_filters = [
                    {"id": template_id},
                    {"_id": template_id}
                ]
                if existing and existing.get("id"):
                    del_filters.append({"id": existing["id"]})
                    del_filters.append({"_id": existing["id"]})
                try:
                    if ObjectId.is_valid(template_id):
                        del_filters.append({"_id": ObjectId(template_id)})
                    if existing and existing.get("id") and ObjectId.is_valid(str(existing["id"])):
                        del_filters.append({"_id": ObjectId(str(existing["id"]))})
                except Exception:
                    pass
                mongo.db["service_templates"].delete_many({"$or": del_filters})
        except Exception:
            pass

        return True

    def match_and_render_template(
        self,
        operator_id: Optional[str],
        niche: str,
        company_name: str,
        recipient_email: str,
        country: str,
        city: str = "",
        tech_stack: Optional[List[str]] = None,
        unsubscribe_url: Optional[str] = None,
        workspace_mode: Optional[str] = None,
    ) -> Dict[str, str]:
        """
        Dynamic Industry/Niche Matching:
        Matches target lead category to the corresponding user-defined template.
        Interpolates template variables:
          {{company_name}}, {{recipient_email}}, {{niche}}, {{country}}, {{city}}, {{tech_stack}}, {{unsubscribe_link}}
        """
        raw_niche = (niche or "").strip()
        # Strip raw search/domain tokens (e.g., "Roofing gmail.com", "site:...", "OR/AND") from rendered email copy
        clean_niche = re.sub(
            r'\b(?:site:\S+|inurl:\S+|intitle:\S+|mailto:\S+|gmail\.com|googlemail\.com|outlook\.com|hotmail\.com|yahoo\.com|icloud\.com|OR|AND|NOT)\b',
            ' ',
            raw_niche,
            flags=re.IGNORECASE,
        )
        clean_niche = " ".join(re.sub(r'["\(\)\|\*]+', ' ', clean_niche).split()).strip(" ,;-")
        stack_str = ", ".join(tech_stack) if tech_stack else ""
        _app_base = os.getenv("APP_BASE_URL", os.getenv("RENDER_EXTERNAL_URL", "https://nexus-pulse-71dp.onrender.com")).strip()
        if _app_base and not _app_base.startswith("http"):
            _app_base = f"https://{_app_base}"
        _recip_enc = urllib.parse.quote(recipient_email, safe="@")
        unsub_link = unsubscribe_url or f"{_app_base}/api/unsubscribe?email={_recip_enc}"

        row = None
        try:
            from database.mongo_engine import get_mongo_engine
            mongo = get_mongo_engine()
            if mongo and mongo.db is not None:
                op_scope: Dict[str, Any] = (
                    {"$or": [{"operator_id": operator_id}, {"tenant_id": operator_id}]}
                    if operator_id else {}
                )
                m_tpls = list(mongo.db.service_templates.find(op_scope))
                if m_tpls and workspace_mode:
                    from database.mongo_engine import normalize_workspace_mode
                    w_m = normalize_workspace_mode(workspace_mode)
                    mode_filtered = [t for t in m_tpls if (t.get("workspace_mode") or "google").lower() in (w_m, "all")]
                    if mode_filtered:
                        m_tpls = mode_filtered
                if m_tpls:
                    # 1. Exact niche match
                    if clean_niche:
                        row = next((t for t in m_tpls if str(t.get("niche") or "").strip().lower() == clean_niche.lower()), None)
                        if not row:
                            row = next(
                                (t for t in m_tpls
                                 if str(t.get("niche") or "").strip() and (
                                     str(t.get("niche") or "").strip().lower() in clean_niche.lower()
                                     or clean_niche.lower() in str(t.get("niche") or "").strip().lower()
                                 )),
                                None,
                            )
                    if not row:
                        row = next((t for t in m_tpls if t.get("is_default")), None)
                    if not row:
                        m_tpls.sort(key=lambda t: str(t.get("created_at") or ""), reverse=True)
                        row = m_tpls[0]
        except Exception:
            row = None

        if not row:
            with self.db.get_connection() as conn:
                # 1. Look for exact or fuzzy niche match strictly for this operator
                query = """
                    SELECT subject_template, body_template
                    FROM service_templates
                    WHERE (operator_id = ? OR tenant_id = ? OR ? IS NULL)
                """
                params: List[Any] = [operator_id, operator_id, operator_id]

                # Try exact niche match first
                row = conn.execute(query + " AND lower(niche) = lower(?) LIMIT 1", params + [clean_niche]).fetchone()

                # Try substring match
                if not row and clean_niche:
                    row = conn.execute(query + " AND (instr(lower(?), lower(niche)) > 0 OR instr(lower(niche), lower(?)) > 0) LIMIT 1", params + [clean_niche, clean_niche]).fetchone()

                # Try default template
                if not row:
                    row = conn.execute(query + " AND is_default = 1 LIMIT 1", params).fetchone()

                # Try any template for this operator
                if not row:
                    row = conn.execute(query + " ORDER BY created_at DESC LIMIT 1", params).fetchone()

        if row:
            subject_tpl = row["subject_template"]
            body_tpl = row["body_template"]
        else:
            # Conversational link-free 1:1 plain-text default template tuned for Primary Inbox placement
            subject_tpl = "{Quick question about|Intro from H.Huddair -} {{company_name}}"
            body_tpl = (
                "Hi {{company_name}} team,\n\n"
                "Do you ever bring in external estimating help when {{niche}} bidding gets busy?\n\n"
                "We support contractors in {{country}} with project pricing and bid prep on an as-needed basis.\n\n"
                "Happy to share how we work if you are the right contact — otherwise feel free to point me to whoever handles this.\n\n"
                "Best,\n"
                "H.Huddair\n\n"
                "Let me know if you'd prefer I not follow up."
            )

        clean_company = re.sub(r'^(?:contact\s+us\s*[:\-–—]?\s*|contact\s+)', '', str(company_name or ""), flags=re.IGNORECASE).strip() or (company_name or "")
        country_display = (country or "Europe").strip()
        if country_display.upper() in ("UK", "US", "USA", "UAE"):
            country_display = f"the {country_display.upper()}"

        clean_city = (city or "").strip()
        if clean_city.lower() in ("", "local", "n/a", "none", "global", (country or "").strip().lower(), country_display.lower()):
            clean_city = ""

        # Collapse "{{city}}, {{country}}" cleanly when city is absent so emails never say "in Local, Texas"
        subj = subject_tpl
        body = body_tpl
        if not clean_city:
            for _pat in (r"\{\{city\}\}\s*,\s*\{\{country\}\}", r"\{\{city\}\}\s+\{\{country\}\}"):
                subj = re.sub(_pat, "{{country}}", subj)
                body = re.sub(_pat, "{{country}}", body)

        # Interpolate variables
        replacements = {
            "{{company_name}}": clean_company,
            "{{recipient_email}}": recipient_email,
            "{{niche}}": clean_niche or "Commercial Projects",
            "{{country}}": country_display,
            "{{city}}": clean_city or country_display,
            "{{tech_stack}}": stack_str,
            "{{unsubscribe_link}}": unsub_link
        }

        for var, val in replacements.items():
            subj = subj.replace(var, val)
            body = body.replace(var, val)

        # Ensure polite, natural 1:1 closing without spam-triggering "reply STOP" footers
        if not re.search(r"reply\s+['\"]?stop['\"]?|prefer\s+(?:not|i\s+don'?t)|not\s+follow\s+up|won'?t\s+follow\s+up|shouldn'?t\s+reach\s+out|isn'?t\s+(?:relevant|a\s+fit)|opt[- ]?out|unsubscribe", body, re.IGNORECASE):
            body += "\n\nLet me know if you'd prefer I not follow up."

        # Sanitize spam triggers (normalize excessive '!' and ALL-CAPS subject)
        sanitized = self.sanitize_content(subj, body)
        # Apply light spintax variation on greetings/closings for deliverability
        spun_body = self._apply_light_spintax(sanitized["body"])
        return {"subject": sanitized["subject"], "body": spun_body}

    @staticmethod
    def _apply_light_spintax(text: str) -> str:
        """
        Applies light synonym variation on email greetings and closings for deliverability.
        Only replaces the FIRST occurrence to avoid over-spinning.
        Uses a content-hash seed so variation is consistent within a session but differs
        across different leads/sends for natural variation.

        Deliverability notes:
        - Use clean plain-text, no HTML tracking pixels or encoded redirect links.
        - Configure SPF/DKIM/DMARC on your sending domain (avoid free @gmail.com for bulk).
        - Respect daily send caps per mailbox (set in Inbox Rotator > daily_limit).
        """
        _SPINTAX_MAP = [
            (
                "Dear Team at",
                ["Dear Team at", "Hello Team at", "Hi Team at", "Good day, Team at"],
            ),
            (
                "Dear Estimating & Project Management Team at",
                [
                    "Dear Estimating & Project Management Team at",
                    "Hello Project Management Team at",
                    "Dear Commercial Estimating Team at",
                ],
            ),
            (
                "Dear Commercial Procurement Team at",
                [
                    "Dear Commercial Procurement Team at",
                    "Hello Procurement Team at",
                    "Dear Procurement Team at",
                ],
            ),
            (
                "Dear Commercial Team at",
                ["Dear Commercial Team at", "Hello Commercial Team at", "Hi Commercial Team at"],
            ),
            (
                "Best regards,",
                ["Best regards,", "Kind regards,", "Warm regards,", "Sincerely,"],
            ),
            (
                "Thank you for your response.",
                [
                    "Thank you for your response.",
                    "Thank you for getting back to us.",
                    "Many thanks for your reply.",
                    "Thanks for reaching out.",
                ],
            ),
            (
                "We are reaching out",
                ["We are reaching out", "We wanted to connect", "We're writing to you"],
            ),
            (
                "Let me know if you'd prefer I not follow up.",
                [
                    "Let me know if you'd prefer I not follow up.",
                    "If this isn't relevant for your team right now, just let me know.",
                    "No worries at all if now isn't a fit — just let me know and I won't follow up.",
                    "Feel free to let me know if I shouldn't reach out again.",
                ],
            ),
        ]
        # Seed randomness from content hash so each unique lead gets its own variation
        seed_val = hash(text[:80]) & 0xFFFFFFFF
        rng = random.Random(seed_val)
        for phrase, variants in _SPINTAX_MAP:
            if phrase in text:
                choice = rng.choice(variants)
                text = text.replace(phrase, choice, 1)
        return text


_global_template_manager = None

def get_template_manager() -> TemplateManager:
    global _global_template_manager
    if _global_template_manager is None:
        _global_template_manager = TemplateManager()
    return _global_template_manager
