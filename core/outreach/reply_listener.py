"""
Nexus-Pulse Enterprise Build
Outreach Engine: IMAP Reply Listener, Bounce Detector & Compliance Suppression
Monitors inbound responses, classifies sentiment, issues instant Hot Lead alerts,
flags delivery bounces with lead suppression, and enforces CAN-SPAM / GDPR opt-out compliance.
"""

import os
import re
import time
import uuid
import imaplib
import email
from email.header import decode_header
from email.utils import parseaddr
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional, Tuple
from database.db_engine import get_db_engine
from .blacklist_manager import get_blacklist_manager, is_public_email_domain, PUBLIC_EMAIL_DOMAINS

# High-intent positive signals
HOT_LEAD_PATTERNS = [
    r"send (?:more|through|over) (?:info|information|details|pricing)",
    r"tender (?:docs|documents|specifications|package|drawings)",
    r"(?:bill of quantities|boq|takeoffs)",
    r"(?:call me|give me a call|let's (?:talk|speak|chat)|meeting)",
    r"(?:schedule|book) (?:a call|a meeting|time)",
    r"(?:interested|send pricing|what are your rates)",
    r"(?:pre-qualification|pqe|subcontractor questionnaire)",
    r"(?:when can you|availability|start date)",
    r"(?:sounds good|happy to connect|please forward)",
    r"(?:quote|proposal|rate card|scope of work)"
]

# Short and single-word positive signals (must bypass opt-out and bounce, immediately HOT_LEAD / INTERESTED)
SHORT_POSITIVE_REPLY_PATTERNS = [
    # Single-word affirmations or positive indicators with optional punctuation
    r"^\s*(?:y|yes|yeah|yep|sure|interested|certainly|definitely|absolutely)\b[.!?,]*\s*$",
    r"^\s*(?:ok|okay|sounds good|count me in|looks good)\b[.!?,]*\s*$",
    # Direct interest statements
    r"\b(?:i(?:'m| am| would be|d be)?\s+(?:very\s+)?interested|we(?:'re| are| would be|d be)?\s+(?:very\s+)?interested)\b",
    r"\b(?:yes[, ]+(?:i(?:'m| am| would be|d be)?\s+interested|we(?:'re| are| would be|d be)?\s+interested|please|sure|let's talk|send(?:\s+details|\s+info|\s+more)?))\b",
    # Calls & discussions
    r"\b(?:let's (?:talk|speak|chat|connect|discuss)|lets (?:talk|speak|chat|connect|discuss))\b",
    r"\b(?:call me|give me a call|can you call|let's schedule|let's book|happy to connect)\b",
    # Requests for details / pricing / quotes
    r"\b(?:please send|send (?:me|us)?\s*(?:more|details|information|info|pricing|a quote|the proposal))\b",
    r"\b(?:send|provide|share|forward|email)\b.{0,45}\b(?:pricing|prices?|rates?|quotes?|proposals?|details|info|documents?|package|specifications?)\b",
    r"\b(?:what (?:are your|is your|is the) (?:rates|pricing|cost|availability))\b",
    r"^\s*(?:sure|yes|yep|yeah|interested)[,\s]+.*",
]

# DNC / GDPR Opt-out signals — STRICT patterns only; require explicit opt-out intent
# Positive/neutral context must NOT trigger these patterns
UNSUBSCRIBE_PATTERNS = [
    r"\bunsubscribe\b",
    r"(?<!\w)stop\s+(?:emails?|emailing|contact(?:ing)?|sending|all\s+emails?)(?!\s+by|\s+at|\s+before|\s+when|\s+if)",
    r"^stop$",
    r"remove (?:me|us|our (?:email|address|company)) (?:from|off)",
    r"do not (?:contact|email|reach out to) (?:me|us)\b",
    r"\bdnc\b",
    r"\bgdpr\s+(?:removal|request|delete)\b",
    r"(?:stop emailing|leave us alone|take me off (?:your|the) (?:list|database))",
    r"(?:cease and desist|reported (?:as|for) spam)",
    r"\bopt[ -]?out\b"
]

# Positive engagement signals — if matched, ALWAYS bypass UNSUBSCRIBE classification
POSITIVE_ENGAGEMENT_PATTERNS = [
    r"(?:send|forward|provide|share) (?:more|through|over|us|me) (?:info|details|pricing|specs|documents?|quote|proposal)",
    r"(?:share|send|provide)\s+(?:a\s+|an\s+)?(?:brief\s+)?(?:overview|summary|deck)",
    r"(?:quick|brief)\s+(?:chat|call)\s+(?:this|next)\s+week\s+works",
    r"(?:call me|give me a call|let's (?:talk|speak|chat|connect)|set up a (?:call|meeting))",
    r"(?:schedule|book) (?:a call|a meeting|time|an appointment)",
    r"(?:interested|please send|happy to|sounds good|look forward)",
    r"(?:what(?:'s| is) (?:your|the) (?:rate|price|cost|availability))",
    r"(?:tender|rfq|rfp|quote|proposal|estimate|scope)",
    r"(?:when (?:can|are|will) you|your availability|start date)",
    r"(?:pre-qual|prequalif|subcontractor questionnaire|vendor list)",
]

# Bounce & Delivery Failure signals
BOUNCE_PATTERNS = [
    r"delivery status notification",
    r"undelivered mail",
    r"mail delivery failed",
    r"mailbox (?:unavailable|full|not found|disabled)",
    r"user unknown",
    r"550 (?:user|mailbox|requested action not taken)",
    r"recipient address rejected",
    r"mailer-daemon",
    r"postmaster@",
    r"address rejected",
    r"host not found",
    r"no such user"
]


def decode_mime_header(header_val: Optional[str]) -> str:
    """Decodes MIME encoded header strings into clean UTF-8 text."""
    if not header_val:
        return ""
    try:
        decoded_parts = []
        for fragment, encoding in decode_header(header_val):
            if isinstance(fragment, bytes):
                decoded_parts.append(fragment.decode(encoding or "utf-8", errors="ignore"))
            else:
                decoded_parts.append(str(fragment))
        return "".join(decoded_parts).strip()
    except Exception:
        return str(header_val).strip()


class ReplyClassifier:
    """Classifies incoming business responses and drafts contextual 1-click responses."""

    @classmethod
    def clean_incoming_inquiry_body(cls, text: str) -> str:
        """
        Removes quoted previous email thread lines (> ...), reply headers
        (On ... wrote:), separators, and email disclaimers so only the new message remains.
        """
        if not text:
            return ""
        # Normalize line breaks
        norm = text.replace("\r\n", "\n").replace("\r", "\n")

        # Strip multi-line "On ... wrote:" blocks (often spanning across lines)
        norm = re.sub(r'(?i)\n\s*on\s+[\s\S]+?wrote:\s*\n[\s\S]*$', '', norm)
        norm = re.sub(r'(?i)^\s*on\s+[\s\S]+?wrote:\s*\n[\s\S]*$', '', norm)
        # Strip German/French/Spanish reply headers
        norm = re.sub(r'(?i)\n\s*am\s+[\s\S]+?schrieb[\s\S]+?:\s*\n[\s\S]*$', '', norm)
        norm = re.sub(r'(?i)\n\s*le\s+[\s\S]+?a écrit[\s\S]+?:\s*\n[\s\S]*$', '', norm)
        norm = re.sub(r'(?i)\n\s*el\s+[\s\S]+?escribió[\s\S]+?:\s*\n[\s\S]*$', '', norm)

        lines = []
        for line in norm.splitlines():
            stripped = line.strip()
            # Stop or skip quoted lines starting with > or | or >>
            if stripped.startswith(">") or stripped.startswith("|"):
                continue
            # Break markers for quoted thread headers and rules
            if re.match(r'^-+\s*(?:original message|forwarded message)\s*-+', stripped, re.IGNORECASE):
                break
            if re.match(r'^_{5,}', stripped) or re.match(r'^-{5,}', stripped):
                break
            if re.match(r'^on\s+.+wrote\s*:\s*$', stripped, re.IGNORECASE):
                break
            if re.match(r'^(?:from|sent|to|subject|date)\s*:\s*.+', stripped, re.IGNORECASE) and len(lines) > 0:
                break
            lines.append(line)

        cleaned = "\n".join(lines).strip()
        cleaned = re.sub(r'\n{3,}', '\n\n', cleaned)
        # Clean stray mismatched trailing/leading quote artifacts from MIME/HTML quote wrappers
        if cleaned.endswith('"') and cleaned.count('"') % 2 == 1 and not cleaned.startswith('"'):
            cleaned = cleaned[:-1].rstrip()
        elif cleaned.startswith('"') and cleaned.count('"') % 2 == 1 and not cleaned.endswith('"'):
            cleaned = cleaned[1:].lstrip()
        elif len(cleaned) >= 2 and cleaned.startswith('"') and cleaned.endswith('"') and cleaned.count('"') == 2:
            cleaned = cleaned[1:-1].strip()
        return cleaned or text.strip()

    @classmethod
    def classify(cls, subject: str, body: str, sender: str = "") -> Tuple[str, bool]:
        """
        Returns: (classification: str, is_hot_lead: bool)
        Classifications: 'INTERESTED', 'UNSUBSCRIBE', 'BOUNCE', 'NEUTRAL'

        Priority order:
          0. Strip quoted thread text and evaluate Short & Single-Word Positive Signals FIRST
          1. HOT_LEAD & POSITIVE_ENGAGEMENT check
          2. BOUNCE check
          3. UNSUBSCRIBE check (strictly on cleaned text & subject, never quoted history)
          4. NEUTRAL fallback
        """
        clean_body = cls.clean_incoming_inquiry_body(body)
        body_lower = (clean_body or "").lower().strip()
        subj_lower = (subject or "").lower().strip()
        combined_text = f"{subj_lower}\n{body_lower}".strip()

        # 0. Check Short & Single-Word Positive Signals FIRST (e.g. "yes", "y", "sure", "interested", "let's talk")
        if any(re.search(pat, body_lower, re.IGNORECASE) for pat in SHORT_POSITIVE_REPLY_PATTERNS) or \
           any(re.search(pat, subj_lower, re.IGNORECASE) for pat in SHORT_POSITIVE_REPLY_PATTERNS):
            return "INTERESTED", True

        # 1. Check Hot Lead / High-Intent Interest
        if any(re.search(pat, combined_text, re.IGNORECASE) for pat in HOT_LEAD_PATTERNS):
            return "INTERESTED", True

        # 2. Check Positive Engagement Signals (bypasses unsubscribe)
        is_positive = any(re.search(pat, combined_text, re.IGNORECASE) for pat in POSITIVE_ENGAGEMENT_PATTERNS)
        if is_positive:
            return "INTERESTED", True

        # 3. Check Bounce / Delivery Failure (checked on raw text as delivery notifications quote headers)
        raw_combined = f"{sender}\n{subject}\n{body}".lower()
        for pat in BOUNCE_PATTERNS:
            if re.search(pat, raw_combined, re.IGNORECASE):
                return "BOUNCE", False

        # 4. Check Unsubscribe / Opt-Out (strictly on cleaned body + subject + sender, never on quoted thread)
        clean_combined = f"{sender}\n{subject}\n{clean_body}".lower()
        for pat in UNSUBSCRIBE_PATTERNS:
            if re.search(pat, clean_combined, re.IGNORECASE):
                return "UNSUBSCRIBE", False

        return "NEUTRAL", False

    @classmethod
    def draft_1click_response(cls, sender_email: str, company_name: str, incoming_body: str, niche: Optional[str] = None, sender_name: Optional[str] = None) -> str:
        """
        Generates a 1-click AI response template written FROM the outreach sender (H.Huddair /
        the logged-in user) TO the interested prospect who replied, contextualized to their latest reply.
        Always signs as the outreach sender, never as the prospect company.
        """
        company_name = re.sub(r'^(?:contact\s+us\s*[:\-–—]?\s*|contact\s+)', '', str(company_name or ""), flags=re.IGNORECASE).strip() or "your organization"
        clean_inquiry = cls.clean_incoming_inquiry_body(incoming_body)
        inq_low = (clean_inquiry or "").lower().strip()
        n = (niche or "").strip().lower()
        # Signing name: normalize all-lowercase usernames (e.g. "huddair sajjad" -> "Huddair Sajjad", "rabiyah" -> "Rabiyah")
        raw_sign = (sender_name or "H.Huddair").strip()
        sign_name = raw_sign.title() if raw_sign == raw_sign.lower() else raw_sign

        # Context-aware opener when prospect replies with scheduling/availability (e.g. "anytime", "tomorrow")
        if re.search(r'\b(anytime|any time|tomorrow|today|this week|next week|morning|afternoon|flexible|whenever|call|zoom|teams|meet)\b', inq_low):
            sched_note = (
                f"Thanks for getting back to us regarding {clean_inquiry[:100].strip()}. "
                if 2 <= len(clean_inquiry.strip()) <= 60 else
                "Thank you for letting us know your availability. "
            )
            return (
                f"Dear Team at {company_name},\n\n"
                f"{sched_note}That works well on our end as well. Would tomorrow at 10:00 AM or 2:00 PM suit you for a brief 10-15 minute introductory call?\n\n"
                f"Please let us know what time works best and we will send over a calendar invite right away.\n\n"
                f"Best regards,\n"
                f"{sign_name} — Commercial Executive Team"
            )

        if "real estate" in n or "property" in n or "brokerage" in n:
            return (
                f"Dear Team at {company_name},\n\n"
                f"Thank you for reaching out regarding luxury property opportunities. We would be delighted to provide full portfolio details, availability, and arrange a private consultation.\n\n"
                f"Please let us know your preferred timeline and specific requirements so we can tailor our presentation.\n\n"
                f"Best regards,\n"
                f"{sign_name} — Executive Client Advisory"
            )
        elif "saas" in n or "software" in n or "tech" in n or "api" in n:
            return (
                f"Dear Team at {company_name},\n\n"
                f"Thank you for your response. We would be pleased to schedule a 15-minute product walkthrough to explore how our workflow automation aligns with your product goals.\n\n"
                f"Please let us know your availability this week for a brief call.\n\n"
                f"Best regards,\n"
                f"{sign_name} — Strategic Accounts Team"
            )
        elif "gym" in n or "fitness" in n:
            return (
                f"Dear Commercial Procurement Team at {company_name},\n\n"
                f"Thank you for your response regarding commercial fitness outfitting and supply. We would be pleased to share our commercial catalog and trade volume pricing.\n\n"
                f"Please let us know if you have upcoming facility upgrades or specific equipment needs.\n\n"
                f"Best regards,\n"
                f"{sign_name} — Commercial Fitness Team"
            )
        elif "construction" in n or "contractor" in n or "mep" in n or "roofing" in n:
            return (
                f"Dear Commercial Team at {company_name},\n\n"
                f"Thank you for your response. We would be pleased to review the tender specifications and project requirements.\n\n"
                f"Please forward the bill of quantities or project scope, and our team will turn around an estimate within 48-72 hours.\n\n"
                f"Best regards,\n"
                f"{sign_name} — Commercial Estimating Team"
            )
        else:
            return (
                f"Dear Team at {company_name},\n\n"
                f"Thank you for your response. We would be delighted to connect and explore commercial collaboration opportunities with {company_name}.\n\n"
                f"Please let us know your availability for a brief 10-15 minute introductory conversation this week.\n\n"
                f"Best regards,\n"
                f"{sign_name} — Commercial Executive Team"
            )


class IMAPReplyListener:
    """
    Background polling service & reply processor:
    Monitors enrolled SMTP/IMAP inboxes, catches delivery failures/bounces,
    suppresses affected leads, flags hot leads, and manages compliance opt-outs.
    """

    def __init__(self):
        self.db = get_db_engine()
        self.blacklist_mgr = get_blacklist_manager()
        # Purge any false-positive suppression entries that may have been created
        # by IMAP poller from enrolled sending mailbox addresses
        self._purge_enrolled_sender_suppressions()

    def _purge_enrolled_sender_suppressions(self) -> None:
        """
        Removes any suppression/blacklist entries that were incorrectly created
        for enrolled sending mailbox addresses. Runs once at startup.
        """
        try:
            with self.db.get_connection() as conn:
                enrolled = conn.execute(
                    "SELECT lower(email_address) FROM mailbox_rotator WHERE is_active = 1"
                ).fetchall()
                for row in enrolled:
                    addr = (row[0] or "").strip()
                    if not addr:
                        continue
                    conn.execute(
                        "DELETE FROM suppressed_entities WHERE lower(entity) = ?", (addr,)
                    )
                    conn.execute(
                        "DELETE FROM dnc_blacklist WHERE lower(entity) = ?", (addr,)
                    )
                    conn.execute(
                        "DELETE FROM blacklist_rules WHERE lower(pattern) = ? AND created_by = 'IMAP_POLLER'",
                        (addr,)
                    )
                conn.commit()
        except Exception:
            pass  # Non-fatal startup cleanup

    def is_suppressed(
        self,
        email_or_domain: str,
        operator_id: Optional[str] = None,
        owner_username: Optional[str] = None,
    ) -> bool:
        """Checks if entity exists in suppression table or DNC list, scoped to user workspace when given."""
        if not email_or_domain:
            return False
        clean = email_or_domain.strip().lower()
        domain = clean.split("@")[-1] if "@" in clean else clean
        owner = (owner_username or "").strip().lower()
        op_id = (operator_id or "").strip()

        # Never treat root public email providers as suppressed
        if "@" not in clean and clean in PUBLIC_EMAIL_DOMAINS:
            return False

        # Also check blacklist patterns
        is_bl, _ = self.blacklist_mgr.is_domain_blacklisted(clean)
        if is_bl:
            return True

        is_pub = is_public_email_domain(domain)

        with self.db.get_connection() as conn:
            if owner or op_id:
                sup_scope = "AND (lower(owner_username) = ? OR operator_id = ? OR owner_username = '' OR owner_username IS NULL)"
                sup_params = [owner, op_id]
                dnc_scope = "AND (lower(owner_username) = ? OR owner_username = '' OR owner_username IS NULL)"
                dnc_params = [owner]
            else:
                sup_scope = ""
                sup_params = []
                dnc_scope = ""
                dnc_params = []

            if is_pub:
                # For public webmail (e.g. gmail.com), ONLY check exact email
                row = conn.execute(
                    f"SELECT id FROM suppressed_entities WHERE lower(entity) = ? {sup_scope}",
                    [clean] + sup_params,
                ).fetchone()
                if row:
                    return True

                dnc_row = conn.execute(
                    f"SELECT id FROM dnc_blacklist WHERE lower(entity) = ? {dnc_scope}",
                    [clean] + dnc_params,
                ).fetchone()
                return dnc_row is not None
            else:
                row = conn.execute(
                    f"SELECT id FROM suppressed_entities WHERE (lower(entity) = ? OR lower(entity) = ?) {sup_scope}",
                    [clean, domain] + sup_params,
                ).fetchone()
                if row:
                    return True

                dnc_row = conn.execute(
                    f"SELECT id FROM dnc_blacklist WHERE (lower(entity) = ? OR lower(entity) = ?) {dnc_scope}",
                    [clean, domain] + dnc_params,
                ).fetchone()
                return dnc_row is not None

    def is_blacklisted(
        self,
        email_or_domain: str,
        operator_id: Optional[str] = None,
        owner_username: Optional[str] = None,
    ) -> bool:
        """Alias for is_suppressed to check blacklisted / suppressed recipients."""
        return self.is_suppressed(email_or_domain, operator_id=operator_id, owner_username=owner_username)

    def _do_suppress(
        self,
        conn: Any,
        clean: str,
        entity_type: str,
        reason: str,
        operator_id: Optional[str] = None,
        owner_username: Optional[str] = None
    ) -> None:
        # Never store or suppress root public email provider domains (e.g. gmail.com)
        if "@" not in clean and clean in PUBLIC_EMAIL_DOMAINS:
            return

        domain = clean.split("@")[-1] if "@" in clean else clean
        is_pub = is_public_email_domain(domain)
        owner = (owner_username or "").strip().lower()

        # 1. Insert into suppressed_entities
        conn.execute("""
            INSERT OR IGNORE INTO suppressed_entities (entity, entity_type, reason, operator_id, owner_username)
            VALUES (?, ?, ?, ?, ?)
        """, (clean, entity_type, reason, operator_id, owner))

        # 2. Maintain dnc_blacklist for backwards compatibility
        conn.execute("""
            INSERT OR IGNORE INTO dnc_blacklist (entity, entity_type, reason, owner_username)
            VALUES (?, ?, ?, ?)
        """, (clean, entity_type, reason, owner))

        # 3. Update deduplication registry scoped by owner if provided
        if owner:
            conn.execute("""
                UPDATE dedup_registry
                SET status = 'BLACKLISTED', last_processed_at = CURRENT_TIMESTAMP
                WHERE normalized_key = ? AND lower(owner_username) = ?
            """, (clean, owner))
        else:
            conn.execute("""
                UPDATE dedup_registry
                SET status = 'BLACKLISTED', last_processed_at = CURRENT_TIMESTAMP
                WHERE normalized_key = ?
            """, (clean,))

        # 4. Terminate followup sequences (exact for public domains, wildcard for custom corporate domains)
        if is_pub or "@" in clean:
            conn.execute("""
                UPDATE followup_sequences
                SET status = 'TERMINATED'
                WHERE lower(recipient_email) = ?
            """, (clean,))
        else:
            conn.execute("""
                UPDATE followup_sequences
                SET status = 'TERMINATED'
                WHERE lower(recipient_email) = ? OR lower(recipient_email) LIKE ?
            """, (clean, f"%@{clean}"))

        # 5. Suppress pending items in outreach queue and strip scheduled_for
        if is_pub or "@" in clean:
            conn.execute("""
                UPDATE outreach_queue
                SET status = 'SUPPRESSED', scheduled_for = NULL, bounce_reason = ?
                WHERE lower(recipient) = ?
                  AND status IN ('PENDING_APPROVAL', 'APPROVED', 'SCHEDULED')
            """, (f"Suppressed: {reason}", clean))
        else:
            conn.execute("""
                UPDATE outreach_queue
                SET status = 'SUPPRESSED', scheduled_for = NULL, bounce_reason = ?
                WHERE (lower(recipient) = ? OR lower(recipient) LIKE ?)
                  AND status IN ('PENDING_APPROVAL', 'APPROVED', 'SCHEDULED')
            """, (f"Suppressed: {reason}", clean, f"%@{clean}"))

    def suppress_entity(
        self,
        entity: str,
        reason: str = "OPT_OUT",
        operator_id: Optional[str] = None,
        owner_username: Optional[str] = None,
        conn: Optional[Any] = None
    ) -> None:
        """
        Adds entity (email or domain) to Global Suppressed Domains/Emails table.
        Terminates pending outreach and sequences.
        Guards against suppressing root public webmail domains.
        """
        if not entity:
            return
        clean = entity.strip().lower()
        if "@" not in clean and clean in PUBLIC_EMAIL_DOMAINS:
            return

        entity_type = "email" if "@" in clean else "domain"

        if conn is not None:
            self._do_suppress(conn, clean, entity_type, reason, operator_id, owner_username)
        else:
            with self.db.get_connection() as c:
                self._do_suppress(c, clean, entity_type, reason, operator_id, owner_username)
                c.commit()

    def process_incoming_reply(
        self,
        sender_email: str,
        subject: str,
        body: str,
        lead_id: Optional[str] = None,
        company_name: Optional[str] = None,
        operator_id: Optional[str] = None,
        in_reply_to: Optional[str] = None,
        references: Optional[str] = None,
        message_id: Optional[str] = None,
        owner_username: Optional[str] = None,
        require_lead_match: bool = False,
        tenant_id: Optional[str] = None,
        default_workspace_mode: Optional[str] = None,
        received_at: Optional[str] = None,
        mailbox_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Processes an incoming response:
        - Resolves originating lead & queue item via recipient email, In-Reply-To, or Re: subjects scoped per workspace.
        - Detects bounces -> flags lead as BOUNCED and suppresses email/domain
        - Detects unsubscribes -> flags as SUPPRESSED and adds to suppressed_entities
        - Detects hot leads -> updates outreach_queue to HOT_LEAD, routes to Hot Leads with 1-click draft
        - Detects neutral replies -> updates outreach_queue to REPLIED
        - Updates live dashboard counters (Sent, Replies, Hot Leads)
        """
        clean_sender = sender_email.strip().lower()
        domain_part = clean_sender.split("@")[-1] if "@" in clean_sender else clean_sender
        public_providers = {"gmail.com", "googlemail.com", "yahoo.com", "ymail.com", "outlook.com", "hotmail.com", "live.com", "icloud.com", "aol.com", "mail.com", "proton.me", "protonmail.com"}
        if domain_part in public_providers:
            local_user = clean_sender.split("@")[0].replace(".", " ").replace("_", " ").replace("-", " ").title()
            comp = company_name or (f"{local_user} (Direct Inquirer)" if len(local_user) > 2 else "Direct Commercial Inquirer")
        else:
            comp = company_name or domain_part.capitalize()
        clean_subject = re.sub(r'^(?:(?:re|aw|wg|fwd|fw|antwort)\s*:\s*)+', '', subject, flags=re.IGNORECASE).strip()

        classification, is_hot = ReplyClassifier.classify(subject, body, clean_sender)
        reply_id = str(uuid.uuid4())
        owner = (owner_username or "").strip().lower()
        op_id = (operator_id or "").strip()
        t_id = (tenant_id or "").strip() or op_id or owner

        with self.db.get_connection() as conn:
            # 1. Multi-vector match against outreach_queue (In-Reply-To, recipient email, or Re: subject)
            matching_q = None

            owner_filter_sql = ""
            owner_params: List[Any] = []
            if t_id or owner or op_id:
                owner_filter_sql = " AND (lower(owner_username) = ? OR operator_id = ? OR tenant_id = ?)"
                owner_params = [owner, op_id, t_id]

            # Vector A: In-Reply-To or References matching tracking_id or message_id
            if in_reply_to:
                clean_irt = in_reply_to.strip().strip("<>")
                sql_a = f"""
                    SELECT * FROM outreach_queue
                    WHERE (tracking_id = ?
                       OR (message_id IS NOT NULL AND (message_id = ? OR message_id = ?))
                       OR ? LIKE '%' || tracking_id || '%')
                       {owner_filter_sql}
                    ORDER BY created_at DESC LIMIT 1
                """
                matching_q = conn.execute(sql_a, [clean_irt, in_reply_to.strip(), f"<{clean_irt}>", in_reply_to] + owner_params).fetchone()

            if not matching_q and references:
                clean_ref = references.strip().strip("<>")
                sql_ref = f"""
                    SELECT * FROM outreach_queue
                    WHERE (tracking_id = ?
                       OR (message_id IS NOT NULL AND message_id LIKE ?)
                       OR ? LIKE '%' || tracking_id || '%')
                       {owner_filter_sql}
                    ORDER BY created_at DESC LIMIT 1
                """
                matching_q = conn.execute(sql_ref, [clean_ref, f"%{clean_ref}%", references] + owner_params).fetchone()

            # Vector B: Recipient email AND Subject match on dispatched/replied/hot leads
            if not matching_q and clean_sender and clean_subject and len(clean_subject) >= 3:
                sql_b = f"""
                    SELECT * FROM outreach_queue
                    WHERE lower(recipient) = ?
                      AND upper(status) IN ('SENT', 'DISPATCHED', 'REPLIED', 'HOT_LEAD', 'CLOSED')
                      AND (lower(trim(subject)) = lower(?)
                         OR lower(trim(subject)) LIKE lower(?)
                         OR lower(?) LIKE '%' || lower(trim(subject)) || '%')
                       {owner_filter_sql}
                    ORDER BY CASE WHEN upper(status) IN ('SENT', 'DISPATCHED') THEN 0 ELSE 1 END,
                             COALESCE(sent_at, dispatched_at, created_at) DESC LIMIT 1
                """
                matching_q = conn.execute(sql_b, [clean_sender, clean_subject, f"%{clean_subject}%", clean_subject] + owner_params).fetchone()

            # Only allow email-only fallback (Vectors C, E, F) when incoming subject is empty/generic.
            # If the incoming email has a specific subject (e.g. "Re: SKS Group"), never cross-pollinate
            # it onto an unrelated lead/campaign (e.g. "Enterprise Rent") that happens to share an email address.
            _generic_subjects = {"", "re", "fwd", "fw", "inquiry", "hello", "hi", "follow up", "followup", "question", "test"}
            _has_specific_subject = bool(clean_subject and len(clean_subject) >= 4 and clean_subject.lower() not in _generic_subjects)

            # Vector C: Recipient email match against the most recently dispatched/active lead (only if no specific subject)
            if not matching_q and clean_sender and not _has_specific_subject:
                sql_c = f"""
                    SELECT * FROM outreach_queue
                    WHERE lower(recipient) = ?
                      AND upper(status) IN ('SENT', 'DISPATCHED', 'REPLIED', 'HOT_LEAD', 'CLOSED')
                       {owner_filter_sql}
                    ORDER BY CASE WHEN upper(status) IN ('SENT', 'DISPATCHED') THEN 0 ELSE 1 END,
                             COALESCE(sent_at, dispatched_at, created_at) DESC LIMIT 1
                """
                matching_q = conn.execute(sql_c, [clean_sender] + owner_params).fetchone()

            # Vector D: Normalized Re: subject match across dispatched/replied leads
            if not matching_q and clean_subject and len(clean_subject) >= 3:
                sql_d = f"""
                    SELECT * FROM outreach_queue
                    WHERE (lower(trim(subject)) = lower(?)
                       OR lower(trim(subject)) LIKE lower(?)
                       OR lower(?) LIKE '%' || lower(trim(subject)) || '%')
                      AND upper(status) IN ('SENT', 'DISPATCHED', 'REPLIED', 'HOT_LEAD', 'CLOSED')
                       {owner_filter_sql}
                    ORDER BY CASE WHEN upper(status) IN ('SENT', 'DISPATCHED') THEN 0 ELSE 1 END,
                             COALESCE(sent_at, dispatched_at, created_at) DESC LIMIT 1
                """
                matching_q = conn.execute(sql_d, [clean_subject, f"%{clean_subject}%", clean_subject] + owner_params).fetchone()

            # Vector E: Fallback recipient match across any status (only if no specific subject)
            if not matching_q and clean_sender and not _has_specific_subject:
                sql_e = f"""
                    SELECT * FROM outreach_queue
                    WHERE lower(recipient) = ?
                       {owner_filter_sql}
                    ORDER BY COALESCE(sent_at, dispatched_at, created_at) DESC LIMIT 1
                """
                matching_q = conn.execute(sql_e, [clean_sender] + owner_params).fetchone()

            # Vector F: Corporate domain fuzzy match on dispatched leads (non-public domains only, and no specific subject mismatch)
            if not matching_q and domain_part and not is_public_email_domain(domain_part) and not _has_specific_subject:
                sql_f = f"""
                    SELECT * FROM outreach_queue
                    WHERE lower(recipient) LIKE ?
                      AND upper(status) IN ('SENT', 'DISPATCHED', 'REPLIED', 'HOT_LEAD', 'APPROVED', 'SCHEDULED')
                      {owner_filter_sql}
                    ORDER BY sent_at DESC, created_at DESC LIMIT 1
                """
                matching_q = conn.execute(sql_f, [f"%@{domain_part}"] + owner_params).fetchone()

            # Fallback to MongoDB Atlas outreach if SQLite has no record yet (try all vectors sequentially!)
            if not matching_q:
                try:
                    from database.mongo_engine import get_mongo_engine
                    mongo = get_mongo_engine()
                    if mongo and mongo.db is not None:
                        m_scope_filter: Optional[Dict[str, Any]] = None
                        if owner or op_id or t_id:
                            m_scope = []
                            if owner:
                                m_scope.append({"owner_username": owner})
                            if op_id:
                                m_scope.append({"operator_id": op_id})
                            if t_id and t_id != op_id and t_id != owner:
                                m_scope.append({"tenant_id": t_id})
                            m_scope_filter = {"$or": m_scope} if len(m_scope) > 1 else m_scope[0]

                        def _m_find_latest(base_q: Dict[str, Any]) -> Optional[Dict[str, Any]]:
                            fq = {"$and": [base_q, m_scope_filter]} if m_scope_filter else base_q
                            try:
                                docs = list(mongo.db.outreach.find(fq).sort("created_at", -1).limit(1))
                                return dict(docs[0]) if docs else None
                            except Exception:
                                d = mongo.db.outreach.find_one(fq)
                                return dict(d) if d else None

                        # Mongo Vector A: In-Reply-To / References
                        if in_reply_to:
                            clean_irt = in_reply_to.strip().strip("<>")
                            matching_q = _m_find_latest({"$or": [{"tracking_id": clean_irt}, {"message_id": in_reply_to.strip()}, {"message_id": f"<{clean_irt}>"}]})
                        if not matching_q and references:
                            clean_ref = references.strip().strip("<>")
                            matching_q = _m_find_latest({"$or": [{"tracking_id": clean_ref}, {"message_id": clean_ref}, {"message_id": f"<{clean_ref}>"}]})

                        active_statuses = ["SENT", "DISPATCHED", "sent", "dispatched", "REPLIED", "replied", "HOT_LEAD", "hot_lead", "CLOSED", "closed"]
                        email_clauses = [{"recipient": clean_sender}, {"recipient_email": clean_sender}, {"primary_email": clean_sender}]

                        # Mongo Vector B: Sender email + Re: subject
                        if not matching_q and clean_sender and clean_subject and len(clean_subject) >= 3:
                            matching_q = _m_find_latest({
                                "$or": email_clauses,
                                "subject": {"$regex": re.escape(clean_subject), "$options": "i"},
                                "status": {"$in": active_statuses},
                            })
                        # Mongo Vector C: Sender email across dispatched/replied (only if no specific subject)
                        if not matching_q and clean_sender and not _has_specific_subject:
                            matching_q = _m_find_latest({
                                "$or": email_clauses,
                                "status": {"$in": active_statuses},
                            })
                        # Mongo Vector D: Subject match across dispatched/replied
                        if not matching_q and clean_subject and len(clean_subject) >= 3:
                            matching_q = _m_find_latest({
                                "subject": {"$regex": re.escape(clean_subject), "$options": "i"},
                                "status": {"$in": active_statuses},
                            })
                        # Mongo Vector E: Sender email across any status (only if no specific subject)
                        if not matching_q and clean_sender and not _has_specific_subject:
                            matching_q = _m_find_latest({"$or": email_clauses})
                except Exception:
                    pass

            # Strict isolation for live IMAP polling: ignore unrelated inbox emails that
            # do not correspond to any outreach lead owned by this user/mailbox.
            if require_lead_match and not matching_q:
                return {
                    "reply_id": None,
                    "sender_email": clean_sender,
                    "company_name": comp,
                    "matched_queue_id": None,
                    "matched_lead_id": None,
                    "classification": classification,
                    "is_hot_lead": False,
                    "is_new_reply": False,
                    "skipped": True,
                    "reason": "NO_MATCHING_OUTREACH_LEAD",
                }

            if matching_q:
                matching_q_dict = dict(matching_q)
                if not lead_id:
                    lead_id = matching_q_dict.get("lead_id")
                if not company_name and matching_q_dict.get("company_name"):
                    comp = matching_q_dict["company_name"]
                if not op_id and matching_q_dict.get("operator_id"):
                    op_id = matching_q_dict["operator_id"]
                if not owner and matching_q_dict.get("owner_username"):
                    owner = (matching_q_dict["owner_username"] or "").strip().lower()
                if not t_id and matching_q_dict.get("tenant_id"):
                    t_id = (matching_q_dict["tenant_id"] or "").strip()
                matching_qid = matching_q_dict.get("id") or matching_q_dict.get("queue_id")
            else:
                matching_q_dict = {}
                matching_qid = None

            lead_niche = None
            if matching_q:
                try:
                    lead_niche = matching_q_dict.get("industry_niche") or matching_q_dict.get("niche") or matching_q_dict.get("target_country")
                except Exception:
                    lead_niche = None

            cleaned_body = ReplyClassifier.clean_incoming_inquiry_body(body)
            display_body = cleaned_body or body.strip()

            # Existing thread check FIRST so follow-up messages ("anytime", "sounds good", etc.)
            # update the existing reply card instead of duplicating or downgrading HOT_LEAD -> REPLIED.
            existing_rep = None
            if message_id:
                if owner or op_id:
                    existing_rep = conn.execute("""
                        SELECT id, is_hot_lead, status FROM inbox_replies
                        WHERE message_id = ? AND (lower(owner_username) = ? OR operator_id = ?)
                        LIMIT 1
                    """, (message_id, owner, op_id)).fetchone()
                else:
                    existing_rep = conn.execute(
                        "SELECT id, is_hot_lead, status FROM inbox_replies WHERE message_id = ? LIMIT 1",
                        (message_id,)
                    ).fetchone()

            if not existing_rep and lead_id:
                if owner or op_id:
                    existing_rep = conn.execute("""
                        SELECT id, is_hot_lead, status FROM inbox_replies
                        WHERE lead_id = ? AND (lower(owner_username) = ? OR operator_id = ?)
                        ORDER BY received_at DESC LIMIT 1
                    """, (lead_id, owner, op_id)).fetchone()
                else:
                    existing_rep = conn.execute("""
                        SELECT id, is_hot_lead, status FROM inbox_replies
                        WHERE lead_id = ?
                        ORDER BY received_at DESC LIMIT 1
                    """, (lead_id,)).fetchone()

            if not existing_rep and clean_sender and clean_subject:
                if owner or op_id:
                    existing_rep = conn.execute("""
                        SELECT id, is_hot_lead, status FROM inbox_replies
                        WHERE lower(sender_email) = ?
                          AND (lower(trim(subject)) LIKE lower(?) OR lower(?) LIKE '%' || lower(trim(subject)) || '%')
                          AND (lower(owner_username) = ? OR operator_id = ?)
                        ORDER BY received_at DESC LIMIT 1
                    """, (clean_sender, f"%{clean_subject}%", clean_subject, owner, op_id)).fetchone()

            # Preserve HOT_LEAD status when a follow-up message arrives on an active hot thread,
            # but keep already-CONVERTED/CLOSED threads closed when receiving a neutral acknowledgement.
            prev_q_stat = str(matching_q_dict.get("status") or "").upper()
            prev_rep_stat = str((existing_rep["status"] if existing_rep else "") or "").upper()
            was_closed = prev_q_stat in ("CLOSED", "CONVERTED", "WON") or prev_rep_stat in ("RESOLVED", "CLOSED", "CONVERTED")
            effective_hot = bool(is_hot)
            if was_closed and classification == "NEUTRAL":
                effective_hot = False
            elif not effective_hot and classification not in ("BOUNCE", "UNSUBSCRIBE"):
                if prev_q_stat in ("HOT_LEAD",):
                    effective_hot = True
                elif existing_rep and existing_rep["is_hot_lead"] and not was_closed:
                    effective_hot = True

            # Generate AI reply for hot leads OR follow-up replies on matched threads
            _needs_ai_reply = effective_hot or (matching_q is not None and classification not in ("BOUNCE", "UNSUBSCRIBE"))
            if _needs_ai_reply:
                ai_reply = ReplyClassifier.draft_1click_response(clean_sender, comp, display_body, niche=lead_niche, sender_name=owner or "H.Huddair")
            else:
                ai_reply = ""
            _def_wm = (default_workspace_mode or "google").strip().lower() or "google"
            if _def_wm == "all":
                _def_wm = "google"
            reply_workspace_mode = (matching_q_dict.get("workspace_mode") or _def_wm).strip().lower() or _def_wm
            snippet = display_body.strip()[:280]

            # Determine if this is a newly detected reply on a dispatched/active lead
            is_new_reply = False
            if matching_q and str(matching_q_dict.get("status") or "").upper() in ("SENT", "DISPATCHED"):
                is_new_reply = True
            elif existing_rep is None and matching_q:
                is_new_reply = True

            # Case 1: BOUNCE
            if classification == "BOUNCE":
                # Extract bounced recipient from body if present
                found_emails_raw = re.findall(r'[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+', body)
                found_emails = [e.rstrip('.') for e in found_emails_raw]
                bounced_recipients = [
                    e.lower() for e in found_emails 
                    if not any(ign in e.lower() for ign in ("mailer-daemon", "postmaster", "mail-server", clean_sender))
                ]
                for br in bounced_recipients:
                    self.suppress_entity(br, reason="BOUNCE", operator_id=op_id, owner_username=owner, conn=conn)
                    br_dom = br.split("@")[-1] if "@" in br else ""
                    if br_dom and not is_public_email_domain(br_dom):
                        self.suppress_entity(br_dom, reason="BOUNCE", operator_id=op_id, owner_username=owner, conn=conn)
                    conn.execute("""
                        UPDATE outreach_queue
                        SET status = 'BOUNCED',
                            scheduled_for = NULL,
                            bounced_at = CURRENT_TIMESTAMP,
                            bounce_reason = ?
                        WHERE lower(recipient) = ?
                          AND (lower(owner_username) = ? OR operator_id = ? OR ? = '')
                    """, (subject[:100], br, owner, op_id, owner or op_id))

                self.suppress_entity(clean_sender, reason="BOUNCE", operator_id=op_id, owner_username=owner, conn=conn)
                if domain_part and not is_public_email_domain(domain_part):
                    self.suppress_entity(domain_part, reason="BOUNCE", operator_id=op_id, owner_username=owner, conn=conn)

                if matching_qid:
                    conn.execute("""
                        UPDATE outreach_queue
                        SET status = 'BOUNCED', scheduled_for = NULL, bounced_at = CURRENT_TIMESTAMP, bounce_reason = ?
                        WHERE id = ?
                    """, (subject[:100], matching_qid))

            # Case 2: UNSUBSCRIBE / OPT-OUT
            elif classification == "UNSUBSCRIBE":
                self.suppress_entity(clean_sender, reason="UNSUBSCRIBE", operator_id=op_id, owner_username=owner, conn=conn)
                if domain_part and not is_public_email_domain(domain_part):
                    self.suppress_entity(domain_part, reason="UNSUBSCRIBE", operator_id=op_id, owner_username=owner, conn=conn)

                try:
                    existing_bl = conn.execute("SELECT id FROM blacklist_rules WHERE lower(pattern) = ?", (clean_sender,)).fetchone()
                    if not existing_bl:
                        conn.execute("""
                            INSERT INTO blacklist_rules (pattern, entity_type, reason, created_by)
                            VALUES (?, 'email', ?, 'IMAP_POLLER')
                        """, (clean_sender, f"Opt-Out / STOP Reply: {subject[:60]}"))
                except Exception:
                    pass

                if matching_qid:
                    conn.execute("""
                        UPDATE outreach_queue
                        SET status = 'SUPPRESSED', scheduled_for = NULL, bounce_reason = 'Suppressed: UNSUBSCRIBE'
                        WHERE id = ?
                    """, (matching_qid,))
                elif owner or op_id:
                    conn.execute("""
                        UPDATE outreach_queue
                        SET status = 'SUPPRESSED', scheduled_for = NULL, bounce_reason = 'Suppressed: UNSUBSCRIBE'
                        WHERE lower(recipient) = ? AND (lower(owner_username) = ? OR operator_id = ?)
                    """, (clean_sender, owner, op_id))

            # Case 3: HOT LEAD
            elif effective_hot:
                if matching_qid:
                    conn.execute("""
                        UPDATE outreach_queue
                        SET status = 'HOT_LEAD',
                            replied_at = CURRENT_TIMESTAMP,
                            reply_snippet = ?
                        WHERE id = ?
                    """, (snippet, matching_qid))
                elif owner or op_id:
                    conn.execute("""
                        UPDATE outreach_queue
                        SET status = 'HOT_LEAD',
                            replied_at = CURRENT_TIMESTAMP,
                            reply_snippet = ?
                        WHERE lower(recipient) = ? AND (lower(owner_username) = ? OR operator_id = ?)
                    """, (snippet, clean_sender, owner, op_id))

            # Case 4: NEUTRAL / STANDARD REPLY (or acknowledgement on already-CLOSED thread)
            else:
                next_q_status = "CLOSED" if was_closed else "REPLIED"
                if matching_qid:
                    conn.execute("""
                        UPDATE outreach_queue
                        SET status = ?,
                            replied_at = CURRENT_TIMESTAMP,
                            reply_snippet = ?
                        WHERE id = ?
                    """, (next_q_status, snippet, matching_qid))
                elif owner or op_id:
                    conn.execute("""
                        UPDATE outreach_queue
                        SET status = ?,
                            replied_at = CURRENT_TIMESTAMP,
                            reply_snippet = ?
                        WHERE lower(recipient) = ? AND (lower(owner_username) = ? OR operator_id = ?)
                          AND status IN ('SENT', 'DISPATCHED', 'APPROVED', 'SCHEDULED')
                    """, (next_q_status, snippet, clean_sender, owner, op_id))

            # Update lead lifecycle stage in vault_leads if lead_id resolved
            if lead_id and classification in ("BOUNCE", "UNSUBSCRIBE"):
                try:
                    conn.execute("UPDATE vault_leads SET unsubscribed = 1 WHERE id = ?", (lead_id,))
                except Exception:
                    pass

            if existing_rep:
                reply_id = existing_rep["id"]
                if was_closed and classification == "NEUTRAL":
                    conn.execute("""
                        UPDATE inbox_replies
                        SET lead_id = COALESCE(?, lead_id),
                            company_name = COALESCE(?, company_name),
                            subject = ?,
                            message_body = ?,
                            classification = ?,
                            is_hot_lead = 0,
                            status = 'RESOLVED',
                            received_at = CURRENT_TIMESTAMP,
                            operator_id = COALESCE(?, operator_id),
                            owner_username = CASE WHEN ? != '' THEN ? ELSE owner_username END,
                            message_id = COALESCE(?, message_id)
                        WHERE id = ?
                    """, (
                        lead_id, comp, subject, display_body, classification,
                        op_id or None, owner, owner, message_id or None,
                        reply_id
                    ))
                else:
                    conn.execute("""
                        UPDATE inbox_replies
                        SET lead_id = COALESCE(?, lead_id),
                            company_name = COALESCE(?, company_name),
                            subject = ?,
                            message_body = ?,
                            classification = ?,
                            is_hot_lead = MAX(is_hot_lead, ?),
                            status = CASE WHEN MAX(is_hot_lead, ?) = 1 THEN 'HOT_LEAD' ELSE status END,
                            ai_suggested_reply = CASE WHEN ? != '' THEN ? ELSE ai_suggested_reply END,
                            received_at = CURRENT_TIMESTAMP,
                            operator_id = COALESCE(?, operator_id),
                            owner_username = CASE WHEN ? != '' THEN ? ELSE owner_username END,
                            message_id = COALESCE(?, message_id)
                        WHERE id = ?
                    """, (
                        lead_id, comp, subject, display_body, classification,
                        1 if effective_hot else 0,
                        1 if effective_hot else 0,
                        ai_reply, ai_reply,
                        op_id or None, owner, owner, message_id or None,
                        reply_id
                    ))
            else:
                conn.execute("""
                    INSERT INTO inbox_replies (
                        id, lead_id, sender_email, company_name, subject,
                        message_body, classification, is_hot_lead, ai_suggested_reply,
                        operator_id, owner_username, message_id, status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    reply_id, lead_id, clean_sender, comp, subject,
                    display_body, classification, 1 if effective_hot else 0, ai_reply,
                    op_id or None, owner, message_id or None,
                    "RESOLVED" if (was_closed and classification == "NEUTRAL") else ("HOT_LEAD" if effective_hot else ("BOUNCED" if classification == "BOUNCE" else ("SUPPRESSED" if classification == "UNSUBSCRIBE" else "REPLIED")))
                ))

            # Terminate active follow-up sequences strictly for this lead when known
            if lead_id:
                conn.execute("UPDATE followup_sequences SET status = 'TERMINATED' WHERE lead_id = ?", (lead_id,))
            else:
                conn.execute("UPDATE followup_sequences SET status = 'TERMINATED' WHERE lower(recipient_email) = ?", (clean_sender,))

            conn.commit()

        # Persist reply & status transitions directly into live MongoDB Atlas
        persisted_mongo = False
        try:
            from database.mongo_engine import get_mongo_engine
            mongo = get_mongo_engine()
            if mongo and mongo.db is not None:
                m_res = mongo.record_incoming_reply(
                    reply_id=reply_id,
                    queue_id=matching_qid,
                    lead_id=lead_id,
                    sender_email=clean_sender,
                    company_name=comp,
                    subject=subject,
                    body=display_body,
                    cleaned_body=cleaned_body,
                    snippet=snippet,
                    classification=classification,
                    is_hot_lead=effective_hot,
                    ai_suggested_reply=ai_reply,
                    operator_id=op_id,
                    owner_username=owner,
                    tenant_id=t_id,
                    message_id=message_id,
                    workspace_mode=reply_workspace_mode,
                    received_at=received_at,
                    mailbox_id=mailbox_id,
                )
                persisted_mongo = bool(m_res and m_res.get("success"))
        except Exception as mex:
            logger.warning(f"[REPLY_LISTENER] MongoDB reply persist error: {mex}")

        alert_msg = "STANDARD_REPLY"
        if effective_hot:
            alert_msg = "HOT_LEAD_DETECTED"
        elif classification == "BOUNCE":
            alert_msg = "DELIVERY_BOUNCE_SUPPRESSED"
        elif classification == "UNSUBSCRIBE":
            alert_msg = "OPT_OUT_SUPPRESSED"

        return {
            "reply_id": reply_id,
            "sender_email": clean_sender,
            "company_name": comp,
            "matched_queue_id": matching_qid,
            "matched_lead_id": lead_id,
            "classification": classification,
            "is_hot_lead": effective_hot,
            "is_new_reply": is_new_reply,
            "reply_snippet": snippet,
            "ai_suggested_reply": ai_reply,
            "operator_id": operator_id,
            "workspace_mode": reply_workspace_mode,
            "received_at": received_at or datetime.now(timezone.utc).isoformat(),
            "persisted_in_mongodb": persisted_mongo,
            "alert": alert_msg,
            "blacklisted": classification in ("UNSUBSCRIBE", "BOUNCE")
        }

    def poll_enrolled_inboxes(
        self,
        operator_id: Optional[str] = None,
        owner_username: Optional[str] = None,
        is_admin: bool = False,
        tenant_id: Optional[str] = None,
        workspace_mode: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Inbound reply synchronization across all enrolled mailboxes (Google IMAP/Webhook,
        Microsoft 365 HTTPS Pull / Push Bridge / Graph / IMAP, Custom SMTP/Bridge) strictly
        scoped to the current user/tenant and optional workspace_mode.
        """
        from datetime import timedelta
        results: List[Dict[str, Any]] = []
        errors: List[str] = []
        bridge_notes: List[str] = []

        owner = (owner_username or "").strip().lower()
        op_id_filter = (operator_id or "").strip()
        t_id_filter = (tenant_id or "").strip() or op_id_filter or owner
        w_mode_filter = (workspace_mode or "").strip().lower()
        if w_mode_filter in ("", "all"):
            w_mode_filter = ""

        mailboxes_by_email: Dict[str, Dict[str, Any]] = {}
        active_targets: set = set()

        with self.db.get_connection() as conn:
            if t_id_filter or owner or op_id_filter:
                sql_mbs = conn.execute("""
                    SELECT id, email_address, imap_host, imap_port, imap_username, imap_password, smtp_password,
                           operator_id, owner_username, COALESCE(tenant_id, operator_id) as tenant_id,
                           COALESCE(provider, '') as provider, COALESCE(webhook_url, '') as webhook_url,
                           COALESCE(workspace_mode, 'google') as workspace_mode
                    FROM mailbox_rotator
                    WHERE is_active = 1 AND (lower(owner_username) = ? OR operator_id = ? OR tenant_id = ?)
                """, (owner, op_id_filter, t_id_filter)).fetchall()
                sql_targets = conn.execute("""
                    SELECT DISTINCT lower(recipient) FROM outreach_queue
                    WHERE lower(owner_username) = ? OR operator_id = ? OR tenant_id = ?
                """, (owner, op_id_filter, t_id_filter)).fetchall()
            else:
                sql_mbs = conn.execute("""
                    SELECT id, email_address, imap_host, imap_port, imap_username, imap_password, smtp_password,
                           operator_id, owner_username, COALESCE(tenant_id, operator_id) as tenant_id,
                           COALESCE(provider, '') as provider, COALESCE(webhook_url, '') as webhook_url,
                           COALESCE(workspace_mode, 'google') as workspace_mode
                    FROM mailbox_rotator
                    WHERE is_active = 1
                """).fetchall()
                sql_targets = conn.execute("SELECT DISTINCT lower(recipient) FROM outreach_queue").fetchall()

            for tr in sql_targets:
                if tr[0]:
                    active_targets.add(tr[0].strip().lower())

            for row in sql_mbs:
                d = dict(row)
                em = (d.get("email_address") or "").strip().lower()
                if em:
                    mailboxes_by_email[em] = d

        # Always merge MongoDB mailboxes strictly scoped to this user/tenant (never skip just because SQLite returned a subset)
        try:
            from database.mongo_engine import get_mongo_engine
            _mongo_eng = get_mongo_engine()
            if _mongo_eng and _mongo_eng.db is not None:
                _mb_scope: list = []
                if owner:
                    _mb_scope.append({"owner_username": owner})
                    _mb_scope.append({"owner_username": owner.lower()})
                if op_id_filter:
                    _mb_scope.append({"operator_id": op_id_filter})
                if t_id_filter:
                    _mb_scope.append({"tenant_id": t_id_filter})
                _mb_query: dict = {
                    "is_active": {"$in": [1, True, "1"]},
                    **({"$or": _mb_scope} if _mb_scope else {}),
                }
                _mongo_mbs = list(_mongo_eng.db.mailboxes.find(_mb_query))
                for doc in _mongo_mbs:
                    em = (doc.get("email_address") or "").strip().lower()
                    if not em:
                        continue
                    existing_mb = mailboxes_by_email.get(em)
                    from .inbox_rotator import detect_mailbox_provider as _det_mb_prov
                    _doc_prov = _det_mb_prov(
                        em,
                        doc.get("provider"),
                        doc.get("smtp_host", ""),
                        doc.get("webhook_url", ""),
                    )
                    _def_ihost = (
                        "graph.microsoft.com" if _doc_prov == "microsoft365"
                        else (f"mail.{em.split('@')[-1]}" if _doc_prov == "custom_smtp" and "@" in em else "imap.gmail.com")
                    )
                    m_rec = {
                        "id": str(doc.get("id") or doc.get("mailbox_id") or doc.get("_id", "")),
                        "email_address": em,
                        "imap_host": (doc.get("imap_host") or _def_ihost).strip(),
                        "imap_port": int(doc.get("imap_port") or (443 if _doc_prov == "microsoft365" else 993)),
                        "imap_username": (doc.get("imap_username") or doc.get("smtp_username") or em).strip(),
                        "imap_password": (doc.get("imap_password") or doc.get("smtp_password") or "").strip(),
                        "smtp_password": (doc.get("smtp_password") or "").strip(),
                        "operator_id": doc.get("operator_id") or op_id_filter,
                        "owner_username": (doc.get("owner_username") or owner or "").strip().lower(),
                        "tenant_id": doc.get("tenant_id") or t_id_filter,
                        "provider": _doc_prov,
                        "workspace_mode": (doc.get("workspace_mode") or "google").strip().lower(),
                        "webhook_url": (doc.get("webhook_url") or "").strip(),
                        "inbound_webhook_url": (doc.get("inbound_webhook_url") or "").strip(),
                        "imap_security": (doc.get("imap_security") or "").strip().lower(),
                        "oauth_access_token": doc.get("oauth_access_token") or "",
                        "oauth_refresh_token": doc.get("oauth_refresh_token") or "",
                        "oauth_expires_at": doc.get("oauth_expires_at") or "",
                        "oauth_client_id": doc.get("oauth_client_id") or "",
                        "oauth_client_secret": doc.get("oauth_client_secret") or "",
                        "oauth_tenant_id": doc.get("oauth_tenant_id") or "",
                        "m365_auth_mode": doc.get("m365_auth_mode") or "",
                    }
                    if not existing_mb:
                        mailboxes_by_email[em] = m_rec
                    else:
                        merged_mb = dict(existing_mb)
                        for mk, mv in m_rec.items():
                            if mv or mk in ("provider", "webhook_url", "imap_security"):
                                merged_mb[mk] = mv
                        mailboxes_by_email[em] = merged_mb

                # Also collect target lead emails from MongoDB outreach scoped to this user
                if _mb_scope:
                    for _odoc in _mongo_eng.db.outreach.find({"$or": _mb_scope}, {"recipient": 1, "recipient_email": 1, "primary_email": 1}):
                        _rem = (_odoc.get("recipient") or _odoc.get("recipient_email") or _odoc.get("primary_email") or "").strip().lower()
                        if _rem:
                            active_targets.add(_rem)
        except Exception as _mb_err:
            errors.append(f"MongoDB mailbox fetch error: {_mb_err}")

        mailboxes = list(mailboxes_by_email.values())

        if not mailboxes:
            return {
                "success": True,
                "processed_count": 0,
                "new_replies_count": 0,
                "processed": [],
                "errors": ["No active mailboxes enrolled in rotator."],
                "timestamp": datetime.now(timezone.utc).isoformat()
            }

        cutoff_dt = datetime.now(timezone.utc) - timedelta(days=7)
        since_date_str = cutoff_dt.strftime("%d-%b-%Y")

        for mb in mailboxes:
            mb_email = mb["email_address"]
            mb_mode = (mb.get("workspace_mode") or "google").strip().lower()
            if w_mode_filter and mb_mode not in (w_mode_filter, "all"):
                continue
            from .inbox_rotator import detect_mailbox_provider as _det_mb_prov2
            mb_prov = _det_mb_prov2(mb_email, mb.get("provider"), mb.get("imap_host", ""), mb.get("webhook_url", ""))
            if mb_prov == "gmail":
                mb_prov = "google"
            def_imap_h = (
                "outlook.office365.com" if mb_prov == "microsoft365"
                else (f"mail.{mb_email.split('@')[-1]}" if mb_prov == "custom_smtp" and "@" in mb_email else "imap.gmail.com")
            )
            host = (mb.get("imap_host") or "").strip() or def_imap_h
            if mb_prov != "google" and "gmail.com" in host.lower():
                host = def_imap_h
            port = int(mb.get("imap_port") or 993)
            user = (mb.get("imap_username") or mb["email_address"] or "").strip()
            raw_pwd = mb.get("imap_password") or mb.get("smtp_password") or ""
            pwd = re.sub(r'\s+', '', raw_pwd)
            mb_owner = (mb.get("owner_username") or owner or "").strip().lower()
            op_id = mb.get("operator_id") or operator_id
            mb_tid = mb.get("tenant_id") or t_id_filter
            inb_pull_url = (mb.get("inbound_webhook_url") or "").strip()

            # Optional HTTPS Inbound Pull URL (Make.com Watch Messages Webhook Response / Power Automate Pull)
            if inb_pull_url and inb_pull_url.startswith("https://"):
                try:
                    import httpx
                    wh_sec = os.getenv("GMAIL_WEBHOOK_SECRET", "NEXUS_PULSE_2026")
                    pull_items = None
                    with httpx.Client(timeout=10.0, follow_redirects=True) as hcl:
                        r_pull = hcl.get(inb_pull_url, params={"action": "sync_replies", "secret": wh_sec, "email": mb_email, "mailbox_id": mb.get("id", "")})
                        if r_pull.status_code in (405, 400):
                            r_pull = hcl.post(inb_pull_url, json={"action": "sync_replies", "secret": wh_sec, "email": mb_email, "mailbox_id": mb.get("id", ""), "user_id": op_id or ""})
                        if 200 <= r_pull.status_code < 300:
                            j_pull = r_pull.json()
                            if isinstance(j_pull, list):
                                pull_items = j_pull
                            elif isinstance(j_pull, dict):
                                pull_items = j_pull.get("replies") or j_pull.get("messages") or j_pull.get("value") or j_pull.get("items") or []
                    if isinstance(pull_items, list):
                        for rep_item in pull_items:
                            if not isinstance(rep_item, dict):
                                continue
                            s_raw = rep_item.get("from_email") or rep_item.get("sender_email") or rep_item.get("from") or rep_item.get("sender") or ""
                            if isinstance(s_raw, dict):
                                s_raw = (s_raw.get("emailAddress") or {}).get("address") or s_raw.get("address") or ""
                            s_addr = str(s_raw).strip().lower()
                            if not s_addr or "@" not in s_addr or s_addr == mb_email.lower():
                                continue
                            b_raw = rep_item.get("body") or rep_item.get("text") or rep_item.get("bodyPreview") or ""
                            if isinstance(b_raw, dict):
                                b_raw = b_raw.get("content") or b_raw.get("text") or ""
                            b_str = str(b_raw).strip()
                            if not b_str and rep_item.get("html"):
                                import html as _h_pl
                                txt_h = re.sub(r"<br\s*/?>|</p>|</div>", "\n", str(rep_item.get("html")), flags=re.IGNORECASE)
                                b_str = _h_pl.unescape(re.sub(r"<[^>]+>", " ", txt_h)).strip()
                            proc = self.process_incoming_reply(
                                sender_email=s_addr,
                                subject=str(rep_item.get("subject") or "Re: Inquiry"),
                                body=b_str or "(Empty reply)",
                                operator_id=op_id,
                                in_reply_to=str(rep_item.get("in_reply_to") or ""),
                                references=str(rep_item.get("references") or ""),
                                message_id=str(rep_item.get("message_id") or rep_item.get("internetMessageId") or ""),
                                owner_username=mb_owner,
                                require_lead_match=False,
                                tenant_id=mb_tid,
                                default_workspace_mode=mb_mode,
                            )
                            if not proc.get("skipped"):
                                results.append(proc)
                        if not (mb.get("oauth_access_token") or mb.get("oauth_refresh_token")) and not (user and pwd):
                            bridge_notes.append(f"{mb_email}: Pulled {len(pull_items)} message(s) via Inbound Pull Bridge.")
                            continue
                except Exception as pull_ex:
                    errors.append(f"{mb_email}: Inbound Pull Bridge error: {pull_ex}")
                    if not (mb.get("oauth_access_token") or mb.get("oauth_refresh_token")) and not (user and pwd):
                        continue

            # M365 / Custom SMTP using Make.com Push Bridge without password/OAuth -> surface live MongoDB webhook replies cleanly
            if mb_prov in ("microsoft365", "custom_smtp") and (mb.get("webhook_url") or "").strip():
                if not (mb.get("oauth_access_token") or mb.get("oauth_refresh_token")) and not (user and pwd):
                    wh_synced = 0
                    try:
                        from database.mongo_engine import get_mongo_engine as _mge_whp, build_mode_filter as _bmf_whp
                        _mwh = _mge_whp()
                        if _mwh and _mwh.db is not None:
                            _wh_tf = _mwh._build_tenant_filter(owner_username=mb_owner, operator_id=op_id, tenant_id=mb_tid)
                            _wh_parts: List[Dict[str, Any]] = []
                            if _wh_tf:
                                _wh_parts.append(_wh_tf)
                            if mb.get("id"):
                                _wh_parts.append({"$or": [{"mailbox_id": str(mb["id"])}, _bmf_whp(mb_mode)]})
                            else:
                                _wh_parts.append(_bmf_whp(mb_mode))
                            _wh_q = {"$and": _wh_parts} if len(_wh_parts) > 1 else _wh_parts[0]
                            wh_synced = int(_mwh.db.inbox_replies.count_documents(_wh_q))
                    except Exception:
                        wh_synced = 0
                    bridge_notes.append(
                        f"{mb_email}: HTTPS Push Bridge active ({wh_synced} synced reply thread(s) in MongoDB via POST /api/webhooks/inbound-reply/{mb.get('id', '')})."
                    )
                    continue

            # Microsoft 365: try HTTPS Port 443 Graph/EWS first, then automatic Outlook IMAP 993 fallback
            if mb_prov == "microsoft365":
                m365_rep: Dict[str, Any] = {}
                try:
                    from .m365_graph import fetch_m365_https_replies
                    m365_rep = fetch_m365_https_replies(mb, since_days=7, limit=50)
                    if m365_rep.get("ok"):
                        try:
                            from database.mongo_engine import get_mongo_engine as _mge_m365
                            _mm365 = _mge_m365()
                            if _mm365 and _mm365.db is not None and mb.get("id"):
                                _mm365.db.mailboxes.update_one(
                                    {"$or": [{"id": mb["id"]}, {"mailbox_id": mb["id"]}]},
                                    {"$set": {
                                        "imap_ok": True,
                                        "graph_ok": True,
                                        "transport_mode": m365_rep.get("transport", "M365_GRAPH_443"),
                                        "last_tested_at": datetime.now(timezone.utc).isoformat(),
                                        "last_test_error": "",
                                    }},
                                )
                        except Exception:
                            pass
                        for item in m365_rep.get("messages") or []:
                            clean_sender = (item.get("sender_email") or "").strip().lower()
                            if not clean_sender or clean_sender in (mb_email.lower(), user.lower()):
                                continue
                            if clean_sender in mailboxes_by_email and clean_sender not in active_targets:
                                continue
                            subject_raw = item.get("subject") or "Re: Inquiry"
                            body_text = item.get("body") or ""
                            raw_message_id = (item.get("message_id") or "").strip()
                            system_noise = (
                                "no-reply@", "noreply@", "notifications@", "googlecommunityteam",
                                "mail-noreply@", "donotreply@", "do-not-reply@", "newsletter@"
                            )
                            if any(sn in clean_sender for sn in system_noise):
                                if not any(re.search(bp, f"{subject_raw} {body_text}", re.IGNORECASE) for bp in BOUNCE_PATTERNS):
                                    continue
                            if raw_message_id:
                                _seen_m365 = False
                                try:
                                    from database.mongo_engine import get_mongo_engine as _mge_mdd
                                    _mdb_mdd = _mge_mdd()
                                    if _mdb_mdd and _mdb_mdd.db is not None:
                                        _dd_q: Dict[str, Any] = {"$or": [{"message_id": raw_message_id}, {"thread_history.message_id": raw_message_id}]}
                                        _dd_tf = _mdb_mdd._build_tenant_filter(owner_username=mb_owner, operator_id=op_id, tenant_id=mb_tid)
                                        if _dd_tf:
                                            _dd_q = {"$and": [_dd_q, _dd_tf]}
                                        if _mdb_mdd.db.inbox_replies.find_one(_dd_q, {"_id": 1}):
                                            _seen_m365 = True
                                except Exception:
                                    pass
                                if _seen_m365:
                                    continue
                            proc = self.process_incoming_reply(
                                sender_email=clean_sender,
                                subject=subject_raw,
                                body=body_text,
                                operator_id=op_id,
                                in_reply_to=item.get("in_reply_to") or "",
                                references=item.get("references") or "",
                                message_id=raw_message_id,
                                owner_username=mb_owner,
                                require_lead_match=True,
                                tenant_id=mb_tid,
                            )
                            if not proc.get("skipped"):
                                results.append(proc)
                        continue
                except Exception as m365_ex:
                    m365_rep = {"ok": False, "detail": f"M365 HTTPS 443 sync error: {m365_ex}"}
                if not (user and pwd):
                    errors.append(f"{mb_email}: {m365_rep.get('detail') or 'Microsoft 365 HTTPS 443 sync failed'}")
                    continue
                host = "outlook.office365.com"
                port = 993

            if not user or not pwd:
                err_msg = f"{mb_email}: Missing IMAP credentials (username or password)"
                errors.append(err_msg)
                continue

            try:
                from .inbox_rotator import build_imap_transport_candidates, classify_mail_error
                imap_cands = build_imap_transport_candidates(
                    mb_email,
                    provider=mb_prov or mb.get("provider"),
                    primary_host=host,
                    primary_port=port,
                    primary_security=mb.get("imap_security", ""),
                )
                mail = None
                last_imap_err = None
                last_imap_host, last_imap_port = host, port
                used_imap_sec = mb.get("imap_security") or ("ssl" if port == 993 else "starttls")
                imap_deadline = time.monotonic() + (14.0 if mb_prov == "custom_smtp" else 12.0)
                max_icands = 8 if mb_prov == "custom_smtp" else 5
                for cand_host, cand_port, cand_sec in imap_cands[:max_icands]:
                    if time.monotonic() >= imap_deadline:
                        last_imap_err = TimeoutError("IMAP connection check timed out")
                        break
                    last_imap_host, last_imap_port = cand_host, cand_port
                    try:
                        if cand_sec == "ssl" or cand_port == 993:
                            mail = imaplib.IMAP4_SSL(cand_host, cand_port, timeout=5)
                        else:
                            mail = imaplib.IMAP4(cand_host, cand_port, timeout=5)
                            if cand_sec == "starttls":
                                mail.starttls()
                        mail.login(user, pwd)
                        host, port, used_imap_sec = cand_host, cand_port, cand_sec
                        break
                    except Exception as _ce:
                        last_imap_err = _ce
                        mail = None
                        if not isinstance(_ce, (TimeoutError, ConnectionRefusedError, OSError, imaplib.IMAP4.error)):
                            break
                if mail is None:
                    err_diag = (
                        classify_mail_error(last_imap_err, last_imap_host, last_imap_port)[1]
                        if (mb_prov == "custom_smtp" and last_imap_err is not None)
                        else f"{type(last_imap_err).__name__}: {str(last_imap_err)}"
                    )
                    # Persist IMAP auth/network diagnostic on mailbox without halting sibling mailbox polling
                    try:
                        from database.mongo_engine import get_mongo_engine as _mge_imf
                        _mimf = _mge_imf()
                        if _mimf and _mimf.db is not None and mb.get("id"):
                            _mimf.db.mailboxes.update_one(
                                {"$or": [{"id": mb["id"]}, {"mailbox_id": mb["id"]}]},
                                {"$set": {"imap_ok": False, "last_tested_at": datetime.now(timezone.utc).isoformat(), "last_test_error": err_diag}},
                            )
                    except Exception:
                        pass
                    # Webhook inbound sync fallback STRICTLY for Google/Gmail only (never Custom SMTP)
                    synced_via_wh = False
                    if mb_prov in ("google", ""):
                        inb_wh = (mb.get("inbound_webhook_url") or mb.get("webhook_url") or os.getenv("INBOUND_REPLY_WEBHOOK_URL", "")).strip()
                        if inb_wh:
                            try:
                                import httpx
                                wh_sec = os.getenv("GMAIL_WEBHOOK_SECRET", "NEXUS_PULSE_2026")
                                with httpx.Client(timeout=8.0, follow_redirects=True) as hcl:
                                    r_in = hcl.get(inb_wh, params={"action": "sync_replies", "secret": wh_sec, "email": mb_email})
                                    if r_in.status_code == 200:
                                        j_in = r_in.json()
                                        if isinstance(j_in, dict) and isinstance(j_in.get("replies"), list):
                                            synced_via_wh = True
                                            for rep_item in j_in["replies"]:
                                                s_addr = (rep_item.get("from") or rep_item.get("sender_email") or "").strip().lower()
                                                if s_addr:
                                                    proc = self.process_incoming_reply(
                                                        sender_email=s_addr,
                                                        subject=rep_item.get("subject", "Re: Inquiry"),
                                                        body=rep_item.get("body", ""),
                                                        operator_id=op_id,
                                                        in_reply_to=rep_item.get("in_reply_to", ""),
                                                        references=rep_item.get("references", ""),
                                                        message_id=rep_item.get("message_id", ""),
                                                        owner_username=mb_owner,
                                                        require_lead_match=True,
                                                        tenant_id=mb_tid,
                                                    )
                                                    if not proc.get("skipped"):
                                                        results.append(proc)
                            except Exception:
                                pass
                    if not synced_via_wh:
                        raise RuntimeError(err_diag) if mb_prov == "custom_smtp" else (last_imap_err or RuntimeError(f"Could not connect to any IMAP server for {mb_email}"))
                    continue

                try:
                    from database.mongo_engine import get_mongo_engine as _mge_imok
                    _mimok = _mge_imok()
                    if _mimok and _mimok.db is not None and mb.get("id"):
                        _mimok.db.mailboxes.update_one(
                            {"$or": [{"id": mb["id"]}, {"mailbox_id": mb["id"]}]},
                            {"$set": {"imap_ok": True, "imap_host": host, "imap_port": port, "imap_security": used_imap_sec, "last_tested_at": datetime.now(timezone.utc).isoformat()}},
                        )
                except Exception:
                    pass
                mail.select("INBOX")

                # Robust 7-day scan: look for messages SINCE cutoff_date (both read and unread)
                status, messages = None, [b""]
                try:
                    status, messages = mail.search(None, f'SINCE "{since_date_str}"')
                except Exception:
                    pass

                if status != "OK" or not messages or not messages[0]:
                    try:
                        status, messages = mail.search(None, f'(SINCE {since_date_str})')
                    except Exception:
                        pass

                if status != "OK" or not messages or not messages[0]:
                    # Fallback to recent messages
                    try:
                        status, messages = mail.search(None, "ALL")
                    except Exception:
                        status, messages = ("NO", [b""])

                if status == "OK" and messages and messages[0]:
                    msg_ids = messages[0].split()
                    # Limit to the most recent 100 messages to maintain speed
                    if len(msg_ids) > 100:
                        msg_ids = msg_ids[-100:]

                    # 2-phase fast pre-filter: batch-fetch headers first so unrelated inbox mail never stalls sync
                    filtered_msg_ids = msg_ids
                    if len(msg_ids) > 5 and (active_targets or any(mailboxes_by_email.keys())):
                        try:
                            seq_arg = b",".join(msg_ids)
                            h_res, h_data = mail.fetch(seq_arg, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT MESSAGE-ID)])")
                            if h_res == "OK" and isinstance(h_data, list) and len(h_data) >= 1:
                                pre_matched: List[bytes] = []
                                parsed_seq_ok = False
                                for hp in h_data:
                                    if isinstance(hp, tuple) and len(hp) >= 2 and isinstance(hp[1], (bytes, bytearray)):
                                        parsed_seq_ok = True
                                        seq_m = re.match(rb'^\s*(\d+)', hp[0] if isinstance(hp[0], (bytes, bytearray)) else str(hp[0]).encode())
                                        m_seq = seq_m.group(1) if seq_m else None
                                        try:
                                            h_msg = email.message_from_bytes(hp[1])
                                            _, h_addr = parseaddr(h_msg.get("From", ""))
                                            h_sender = (h_addr or "").strip().lower()
                                            h_subj = decode_mime_header(h_msg.get("Subject", ""))
                                            h_comb = f"{h_subj} {h_sender}"
                                            is_tgt = bool(h_sender and (not active_targets or h_sender in active_targets))
                                            is_bnc = any(re.search(bp, h_comb, re.IGNORECASE) for bp in BOUNCE_PATTERNS)
                                            if m_seq and (is_tgt or is_bnc) and h_sender not in (mb_email.lower(), user.lower()):
                                                pre_matched.append(m_seq)
                                        except Exception:
                                            if m_seq:
                                                pre_matched.append(m_seq)
                                if parsed_seq_ok:
                                    filtered_msg_ids = pre_matched
                        except Exception:
                            filtered_msg_ids = msg_ids

                    for msg_id in filtered_msg_ids:
                        try:
                            res, msg_data = mail.fetch(msg_id, "(RFC822)")
                            if not msg_data or res != "OK":
                                continue

                            for response_part in msg_data:
                                if isinstance(response_part, tuple):
                                    msg = email.message_from_bytes(response_part[1])
                                    sender = msg.get("From", "")
                                    subject_raw = decode_mime_header(msg.get("Subject", ""))
                                    in_reply_to = msg.get("In-Reply-To", "")
                                    references = msg.get("References", "")
                                    # Extract Message-ID for tenant-scoped deduplication
                                    raw_message_id = (msg.get("Message-ID", "") or "").strip()
                                    body_text = ""
                                    html_fallback = ""
                                    if msg.is_multipart():
                                        for part in msg.walk():
                                            ctype = part.get_content_type()
                                            charset = part.get_content_charset() or "utf-8"
                                            if ctype == "text/plain":
                                                payload = part.get_payload(decode=True)
                                                if payload:
                                                    body_text += payload.decode(charset, errors="ignore")
                                            elif ctype == "text/html" and not html_fallback:
                                                payload = part.get_payload(decode=True)
                                                if payload:
                                                    html_fallback += payload.decode(charset, errors="ignore")
                                    else:
                                        charset = msg.get_content_charset() or "utf-8"
                                        payload = msg.get_payload(decode=True)
                                        if payload:
                                            decoded_p = payload.decode(charset, errors="ignore")
                                            if msg.get_content_type() == "text/html":
                                                html_fallback = decoded_p
                                            else:
                                                body_text = decoded_p

                                    if not body_text.strip() and html_fallback.strip():
                                        import html as _h_mod
                                        txt_h = re.sub(r'<br\s*/?>|</p>|</div>', '\n', html_fallback, flags=re.IGNORECASE)
                                        txt_h = re.sub(r'<[^>]+>', ' ', txt_h)
                                        body_text = _h_mod.unescape(txt_h).strip()

                                    # Parse sender strictly using parseaddr
                                    _, parsed_addr = parseaddr(sender)
                                    clean_sender = (parsed_addr or "").strip().lower()
                                    if not clean_sender:
                                        sender_match = re.search(r'[\w\.-]+@[\w\.-]+', sender)
                                        clean_sender = sender_match.group(0).lower().strip() if sender_match else sender.lower().strip()

                                    mb_email_clean = (mb_email or "").strip().lower()
                                    user_clean = (user or "").strip().lower()

                                    # 1. Ignore self-sent emails from the mailbox itself
                                    if clean_sender in (mb_email_clean, user_clean):
                                        continue

                                    # 2. Ignore emails from own sending mailboxes unless they match an active target lead
                                    if clean_sender in mailboxes_by_email and clean_sender not in active_targets:
                                        continue

                                    # 3. Ignore automated system notifications unless they match bounce patterns
                                    system_noise = (
                                        "no-reply@", "noreply@", "notifications@", "googlecommunityteam",
                                        "mail-noreply@", "donotreply@", "do-not-reply@", "newsletter@"
                                    )
                                    if any(sn in clean_sender for sn in system_noise):
                                        combined_check = f"{subject_raw} {body_text}"
                                        is_bounce = any(re.search(bp, combined_check, re.IGNORECASE) for bp in BOUNCE_PATTERNS)
                                        if not is_bounce:
                                            continue

                                    # 4. Tenant-scoped Message-ID deduplication
                                    #    Skip ONLY if this exact message was already processed for THIS owner/tenant
                                    if raw_message_id:
                                        _already_seen = False
                                        _mdb_dd = None
                                        try:
                                            from database.mongo_engine import get_mongo_engine as _mge_dd
                                            _mdb_dd = _mge_dd()
                                        except Exception:
                                            _mdb_dd = None
                                        _live_mongo_dd = bool(_mdb_dd and _mdb_dd.is_live_mongo())
                                        if _mdb_dd and _mdb_dd.db is not None:
                                            try:
                                                _dd_q: Dict[str, Any] = {
                                                    "$or": [
                                                        {"message_id": raw_message_id},
                                                        {"thread_history.message_id": raw_message_id},
                                                    ]
                                                }
                                                _dd_tf = _mdb_dd._build_tenant_filter(owner_username=mb_owner, operator_id=op_id, tenant_id=mb_tid)
                                                if _dd_tf:
                                                    _dd_q = {"$and": [_dd_q, _dd_tf]}
                                                _mg_seen = _mdb_dd.db.inbox_replies.find_one(_dd_q, {"_id": 1})
                                                if _mg_seen:
                                                    _already_seen = True
                                            except Exception:
                                                pass
                                        if not _already_seen and not _live_mongo_dd:
                                            with self.db.get_connection() as dedup_conn:
                                                if mb_owner or op_id:
                                                    _sq_seen = dedup_conn.execute(
                                                        "SELECT id FROM inbox_replies WHERE message_id = ? AND (lower(owner_username) = ? OR operator_id = ?) LIMIT 1",
                                                        (raw_message_id, mb_owner, op_id)
                                                    ).fetchone()
                                                else:
                                                    _sq_seen = dedup_conn.execute(
                                                        "SELECT id FROM inbox_replies WHERE message_id = ? LIMIT 1",
                                                        (raw_message_id,)
                                                    ).fetchone()
                                                if _sq_seen:
                                                    _already_seen = True
                                        if _already_seen:
                                            continue

                                    proc = self.process_incoming_reply(
                                        sender_email=clean_sender,
                                        subject=subject_raw,
                                        body=body_text,
                                        operator_id=op_id,
                                        in_reply_to=in_reply_to,
                                        references=references,
                                        message_id=raw_message_id,
                                        owner_username=mb_owner,
                                        require_lead_match=True,
                                        tenant_id=mb_tid,
                                    )
                                    if not proc.get("skipped"):
                                        results.append(proc)
                        except Exception as msg_err:
                            errors.append(f"{mb_email} msg fetch error: {str(msg_err)}")

                mail.logout()
            except Exception as e:
                err_msg = f"{mb_email} ({host}:{port}): {type(e).__name__} - {str(e)}"
                errors.append(err_msg)

        new_replies_count = sum(1 for r in results if r.get("is_new_reply"))

        return {
            "success": len(errors) == 0,
            "processed_count": len(results),
            "new_replies_count": new_replies_count,
            "processed": results,
            "bridge_notes": bridge_notes,
            "errors": errors,
            "timestamp": datetime.now(timezone.utc).isoformat()
        }

    def get_hot_lead_alerts(
        self,
        operator_id: Optional[str] = None,
        owner_username: Optional[str] = None,
        is_admin: bool = False,
        workspace_mode: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Returns hot lead replies requiring action, filtered by tenant/user & workspace_mode, backed by live MongoDB."""
        owner = (owner_username or "").strip().lower()
        op_id = (operator_id or "").strip()

        # 1. Fetch from live MongoDB Atlas inbox_replies
        mongo_hot = []
        try:
            from database.mongo_engine import get_mongo_engine
            mongo = get_mongo_engine()
            if mongo and mongo.db is not None:
                mongo_hot = mongo.find_hot_leads(operator_id=op_id, owner_username=owner, is_admin=is_admin, workspace_mode=workspace_mode)
                if mongo.is_live_mongo():
                    return mongo_hot
        except Exception:
            pass

        # 2. Fetch from SQLite inbox_replies (excluding RESOLVED/CLOSED conversions)
        sql_rows = []
        with self.db.get_connection() as conn:
            if is_admin and not op_id:
                admin_identities = [v for v in [owner, op_id, "admin", "h.huddair"] if v]
                placeholders_adm = ",".join(["?" for _ in admin_identities])
                sql_rows = conn.execute(f"""
                    SELECT id, lead_id, sender_email, company_name, subject,
                           message_body, classification, ai_suggested_reply, received_at, status,
                           operator_id, owner_username, message_id
                    FROM inbox_replies
                    WHERE is_hot_lead = 1
                      AND COALESCE(upper(status), '') NOT IN ('RESOLVED', 'CLOSED', 'CONVERTED')
                      AND (lower(owner_username) IN ({placeholders_adm}) OR operator_id IN ({placeholders_adm}))
                    ORDER BY received_at DESC
                """, admin_identities + admin_identities).fetchall()
            elif owner or op_id:
                sql_rows = conn.execute("""
                    SELECT id, lead_id, sender_email, company_name, subject,
                           message_body, classification, ai_suggested_reply, received_at, status,
                           operator_id, owner_username, message_id
                    FROM inbox_replies
                    WHERE is_hot_lead = 1
                      AND COALESCE(upper(status), '') NOT IN ('RESOLVED', 'CLOSED', 'CONVERTED')
                      AND (lower(owner_username) = ? OR operator_id = ?)
                    ORDER BY received_at DESC
                """, (owner, op_id)).fetchall()
            else:
                sql_rows = conn.execute("""
                    SELECT id, lead_id, sender_email, company_name, subject,
                           message_body, classification, ai_suggested_reply, received_at, status,
                           operator_id, owner_username, message_id
                    FROM inbox_replies
                    WHERE is_hot_lead = 1
                      AND COALESCE(upper(status), '') NOT IN ('RESOLVED', 'CLOSED', 'CONVERTED')
                    ORDER BY received_at DESC
                """).fetchall()

        all_items = [dict(m) for m in mongo_hot]
        seen_ids = {str(item.get("id") or item.get("_id") or "") for item in all_items if (item.get("id") or item.get("_id"))}
        for r in sql_rows:
            d = dict(r)
            rid = str(d.get("id") or "")
            if rid and rid not in seen_ids:
                all_items.append(d)
                seen_ids.add(rid)

        all_items.sort(key=lambda x: str(x.get("received_at") or x.get("updated_at") or ""), reverse=True)

        seen = set()
        deduped = []
        for item in all_items:
            if str(item.get("status") or "").upper() in ("RESOLVED", "CLOSED", "CONVERTED"):
                continue
            msg_id = (item.get("message_id") or "").strip()
            lid = (item.get("lead_id") or "").strip()
            subj = re.sub(r'^(?:(?:re|aw|wg|fwd|fw)\s*:\s*)+', '', (item.get("subject") or ""), flags=re.IGNORECASE).strip().lower()
            sender = (item.get("sender_email") or "").strip().lower()
            item_id = str(item.get("id") or item.get("_id") or "").strip()

            if lid:
                key = f"lead:{lid}"
            elif sender and subj:
                key = f"sender:{sender}:{subj}"
            elif msg_id:
                key = f"msg:{msg_id}"
            elif item_id:
                key = f"id:{item_id}"
            else:
                key = f"sender:{sender}"

            if key in seen:
                continue
            seen.add(key)
            deduped.append(item)
        return deduped

    def get_all_replies(
        self,
        operator_id: Optional[str] = None,
        owner_username: Optional[str] = None,
        is_admin: bool = False,
        workspace_mode: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Returns all logged replies, filtered by tenant/user & workspace_mode, backed by live MongoDB."""
        owner = (owner_username or "").strip().lower()
        op_id = (operator_id or "").strip()

        # 1. Fetch from live MongoDB Atlas inbox_replies
        mongo_replies = []
        try:
            from database.mongo_engine import get_mongo_engine
            mongo = get_mongo_engine()
            if mongo and mongo.db is not None:
                mongo_replies = mongo.find_all_replies(operator_id=op_id, owner_username=owner, is_admin=is_admin, workspace_mode=workspace_mode)
                if mongo.is_live_mongo():
                    return mongo_replies
        except Exception:
            pass

        # 2. Fetch from SQLite inbox_replies
        sql_rows = []
        with self.db.get_connection() as conn:
            if is_admin and not op_id:
                sql_rows = conn.execute("""
                    SELECT id, lead_id, sender_email, company_name, subject,
                           message_body, classification, is_hot_lead, received_at, status,
                           operator_id, owner_username, message_id
                    FROM inbox_replies
                    WHERE (lower(owner_username) = ? OR operator_id = ? OR owner_username = '' OR owner_username IS NULL)
                    ORDER BY received_at DESC
                """, (owner, op_id)).fetchall()
            elif owner or op_id:
                sql_rows = conn.execute("""
                    SELECT id, lead_id, sender_email, company_name, subject,
                           message_body, classification, is_hot_lead, received_at, status,
                           operator_id, owner_username, message_id
                    FROM inbox_replies
                    WHERE (lower(owner_username) = ? OR operator_id = ?)
                    ORDER BY received_at DESC
                """, (owner, op_id)).fetchall()
            else:
                sql_rows = conn.execute("""
                    SELECT id, lead_id, sender_email, company_name, subject,
                           message_body, classification, is_hot_lead, received_at, status,
                           operator_id, owner_username, message_id
                    FROM inbox_replies
                    ORDER BY received_at DESC
                """).fetchall()

        all_items = [dict(m) for m in mongo_replies]
        seen_ids = {str(item.get("id") or item.get("_id") or "") for item in all_items if (item.get("id") or item.get("_id"))}
        for r in sql_rows:
            d = dict(r)
            rid = str(d.get("id") or "")
            if rid and rid not in seen_ids:
                all_items.append(d)
                seen_ids.add(rid)

        seen = set()
        deduped = []
        for item in all_items:
            msg_id = (item.get("message_id") or "").strip()
            lid = (item.get("lead_id") or "").strip()
            subj = (item.get("subject") or "").strip().lower()
            sender = (item.get("sender_email") or "").strip().lower()
            item_id = str(item.get("id") or item.get("_id") or "").strip()

            if msg_id:
                key = f"msg:{msg_id}"
            elif lid and subj:
                key = f"lead:{lid}:{subj}"
            elif lid:
                key = f"lead:{lid}"
            elif item_id:
                key = f"id:{item_id}"
            else:
                key = f"sender:{sender}:{subj}"

            if key in seen:
                continue
            seen.add(key)
            deduped.append(item)
        return deduped

    def get_suppressed_entities(
        self,
        operator_id: Optional[str] = None,
        owner_username: Optional[str] = None,
        tenant_id: Optional[str] = None,
        is_admin: bool = False,
    ) -> List[Dict[str, Any]]:
        """Returns list of suppressed entities for CAN-SPAM / GDPR compliance, strictly scoped per user/tenant."""
        owner = (owner_username or "").strip().lower()
        op_id = (operator_id or "").strip()
        t_id = (tenant_id or "").strip()

        try:
            from database.mongo_engine import get_mongo_engine
            mongo = get_mongo_engine()
            if mongo and mongo.is_live_mongo():
                user_ctx = {"role": "admin" if is_admin else "operator", "id": op_id, "tenant_id": t_id or op_id, "username": owner}
                sf = mongo.build_scope_filter(current_user=user_ctx)
                q = {"$and": [{"unsubscribed": True}, sf]} if sf else {"unsubscribed": True}
                docs = []
                for d in mongo.db.leads.find(q).sort("unsubscribed_at", -1):
                    docs.append({
                        "id": d.get("lead_id") or str(d.get("_id", "")),
                        "entity": d.get("primary_email") or d.get("recipient_email") or "",
                        "entity_type": "email",
                        "reason": d.get("unsubscribe_reason") or "UNSUBSCRIBE",
                        "operator_id": d.get("operator_id", ""),
                        "owner_username": d.get("owner_username", ""),
                        "suppressed_at": d.get("unsubscribed_at") or d.get("updated_at") or "",
                    })
                return docs
        except Exception:
            pass

        with self.db.get_connection() as conn:
            if t_id or owner or op_id:
                rows = conn.execute("""
                    SELECT id, entity, entity_type, reason, operator_id, owner_username, suppressed_at
                    FROM suppressed_entities
                    WHERE (lower(owner_username) = ? OR operator_id = ? OR operator_id = ?)
                    ORDER BY suppressed_at DESC
                """, (owner, op_id, t_id or op_id)).fetchall()
            else:
                rows = conn.execute("""
                    SELECT id, entity, entity_type, reason, operator_id, owner_username, suppressed_at
                    FROM suppressed_entities
                    ORDER BY suppressed_at DESC
                """).fetchall()
            return [dict(r) for r in rows]


_global_reply_listener = None

def get_reply_listener() -> IMAPReplyListener:
    global _global_reply_listener
    if _global_reply_listener is None:
        _global_reply_listener = IMAPReplyListener()
    return _global_reply_listener
